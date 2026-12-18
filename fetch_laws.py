import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

LAW_API_OC = os.environ.get("LAW_API_OC", "").strip()

BASE_SEARCH_URL = "https://www.law.go.kr/DRF/lawSearch.do"
BASE_SERVICE_URL = "https://www.law.go.kr/DRF/lawService.do"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; FireLawMonitor/1.3)"}
KST = timezone(timedelta(hours=9))
DATA_FILE = "data.json"
MAX_ARCHIVE_ITEMS = 500
FILTER_VER = 3

FIRE_KEYWORDS = (
    # 기관·공통
    "소방",
    "화재",
    "위험물",
    "다중이용업소",
    "화재안전성능기준",
    "화재안전기술기준",
    "NFPC",
    "NFTC",
    "119구조",
    "119구급",
    "119긴급",
    # 소화설비
    "소화설비",
    "소화기구",
    "간이소화용구",
    "소화약제",
    "자동소화장치",
    "옥내소화전",
    "옥외소화전",
    "스프링클러",
    "물분무",
    "미분무",
    "포소화",
    "이산화탄소소화",
    "할론소화",
    "할로겐화물",
    "불활성기체",
    "청정소화",
    "분말소화",
    "고체에어로졸",
    # 경보설비
    "경보설비",
    "비상경보",
    "단독경보형",
    "자동화재탐지",
    "시각경보",
    "비상방송",
    "자동화재속보",
    "누전경보",
    "가스누설경보",
    # 피난구조설비
    "피난기구",
    "피난구조",
    "인명구조기구",
    "완강기",
    "유도등",
    "유도표지",
    "피난유도선",
    "비상조명등",
    # 소화용수·소화활동설비
    "소화용수",
    "제연설비",
    "제연경계",
    "배연설비",
    "연결송수관",
    "연결살수",
    "비상콘센트",
    "무선통신보조",
    # 방염·방화구획
    "방염",
    "방화문",
    "방화셔터",
    "방화구획",
)

SEARCH_KEYWORDS = ("소방", "화재", "국립소방연구원", "무선통신보조", "위험물")

MINISTRY_HINTS = (
    "소방청", "국립소방연구원", "중앙소방학교", "한국소방산업기술원",
    "행정안전부", "국토교통부", "산업통상자원부", "고용노동부",
    "환경부", "기후에너지환경부", "보건복지부", "법제처", "경찰청",
    "해양경찰청", "산림청", "중소벤처기업부", "국방부", "교육부",
    "기획재정부", "재정경제부", "과학기술정보통신부", "농림축산식품부",
    "해양수산부", "문화체육관광부", "여성가족부", "성평등가족부",
    "외교부", "통일부", "법무부", "국가보훈부", "인사혁신처",
    "식품의약품안전처", "국가유산청", "관세청", "조달청", "통계청",
    "기상청", "방위사업청", "특허청", "지식재산처", "질병관리청",
    "원자력안전위원회", "금융위원회", "공정거래위원회",
    "개인정보보호위원회", "국민권익위원회",
)


def now_kst() -> datetime:
    return datetime.now(KST)


def format_date(yyyymmdd: str) -> str:
    digits = re.sub(r"\D", "", yyyymmdd or "")
    if len(digits) == 8:
        return f"{digits[:4]}.{digits[4:6]}.{digits[6:8]}"
    return yyyymmdd.strip() if yyyymmdd else "-"


def norm_text(s: str | None) -> str:
    return re.sub(r"\s+", "", (s or ""))


def clean_text(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(
        r"</?(?:p|div|span|font|b|strong|em|i|u|sup|sub|table|thead|tbody|tr|td|th)\b[^>]*>",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def detect_apply_type(text: str) -> str:
    if not text:
        return "신규적용"
    if any(k in text for k in ["소급", "기존 특정소방대상물", "이미 설치된", "종전의 특정소방대상물", "설치되어 있는"]):
        return "소급적용"
    if any(k in text for k in ["유예", "경과조치", "년 이내", "개월 이내", "부터 적용", "건축허가", "착공신고"]):
        return "유예기간"
    return "신규적용"


def get_full_text(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    return clean_text("".join(elem.itertext()))


def get_combined_text(root: ET.Element, xpaths: list[str]) -> str:
    for xp in xpaths:
        parts = [txt for el in root.findall(xp) if (txt := get_full_text(el))]
        if parts:
            return "\n".join(parts)
    return ""


def pick_latest_addendum(body_root: ET.Element, prom_digits: str) -> str:
    addendums = body_root.findall(".//부칙단위")
    if not addendums:
        return ""
    chosen = None
    if prom_digits:
        matching = [
            a for a in addendums
            if re.sub(r"\D", "", a.findtext("부칙공포일자", "") or "") == prom_digits
        ]
        if matching:
            chosen = matching[-1]
    if chosen is None:
        dated = [
            (re.sub(r"\D", "", a.findtext("부칙공포일자", "") or ""), idx, a)
            for idx, a in enumerate(addendums)
        ]
        dated_valid = [d for d in dated if d[0]]
        chosen = max(dated_valid, key=lambda x: (x[0], x[1]))[2] if dated_valid else addendums[-1]
    return "\n".join(
        txt for p in chosen.findall(".//부칙내용") if (txt := get_full_text(p))
    )


def is_noise_diff(text: str) -> bool:
    stripped = re.sub(r"\s+", "", text or "")
    if not stripped:
        return True
    return bool(
        re.fullmatch(
            r"[①-⑳\d.·ㆍ\-]*(?:\(?(?:현행과같음|생략)\)?)",
            stripped,
        )
    )


def is_fire_title(title: str) -> bool:
    t_lower = (title or "").lower()
    return any(k.lower() in t_lower for k in FIRE_KEYWORDS)


def is_fire_notice(title: str, ministry: str = "") -> bool:
    return is_fire_title(title) or ("소방" in (ministry or ""))


def extract_notice_url_key(url: str) -> str:
    m = re.search(r"/gcom/(oglmpp|admpp)/(\d+)", url or "", flags=re.IGNORECASE)
    return f"{m.group(1).lower()}/{m.group(2)}" if m else ""


def fetch_xml(url: str, params: dict) -> tuple[ET.Element | None, str]:
    try:
        res = requests.get(url, params=params, headers=HEADERS, timeout=20)
        res.raise_for_status()
        text = res.text.strip()
        if "<html" in text.lower() or ("인증" in text[:300] and "<" not in text[:50]):
            return None, "API 인증 오류(승인 대기 중이거나 OC 아이디 확인 필요)"
        root = ET.fromstring(res.content)
        err_msg = root.findtext(".//msg") or root.findtext(".//error")
        if err_msg:
            return None, f"API 응답 메시지: {err_msg}"
        return root, "OK"
    except Exception as e:
        return None, str(e)


def classify_equip_group(text: str) -> str:
    if any(k in text for k in ["소화기", "스프링클러", "옥내소화전", "옥외소화전", "물분무", "미분무", "포소화", "이산화탄소", "할론", "청정소화", "분말소화"]):
        return "소화설비"
    if any(k in text for k in ["감지기", "자동화재탐지", "경보", "비상방송", "시각경보", "속보", "누전경보", "가스누설"]):
        return "경보설비"
    if any(k in text for k in ["제연", "배연", "연결송수관", "연결살수", "비상콘센트", "무선통신보조", "소화용수", "피난", "유도등", "비상조명"]):
        return "소화활동·피난설비"
    return "기타"


def fetch_law_detail(mst: str, fallback_name: str, category: str) -> dict | None:
    body_root, status = fetch_xml(BASE_SERVICE_URL, {
        "OC": LAW_API_OC,
        "target": "law",
        "MST": mst,
        "type": "XML",
    })
    if body_root is None:
        print(f"[본문 조회 실패] {fallback_name}: {status}")
        return None

    basic = body_root.find("기본정보")
    law_name = (basic.findtext("법령명_한글") if basic is not None else None) or fallback_name
    prom_raw = basic.findtext("공포일자", "") if basic is not None else ""
    prom_digits = re.sub(r"\D", "", prom_raw or "")
    prom_date = format_date(prom_raw)
    eff_date = format_date(basic.findtext("시행일자", "") if basic is not None else "")
    rev_type = (basic.findtext("제개정구분") if basic is not None else "") or "개정"

    reason = get_combined_text(body_root, [".//제개정이유내용", ".//개정이유내용"])
    if not reason:
        reason = f"{law_name} ({rev_type}) — 상세 개정이유는 국가법령정보센터 원문에서 확인하세요."

    latest_addendum = pick_latest_addendum(body_root, prom_digits)

    annex_tags = []
    for annex in body_root.findall(".//별표단위"):
        num_raw = (annex.findtext("별표번호") or "").strip()
        num_int = int(num_raw) if num_raw.isdigit() else -1
        if "소방시설 설치 및 관리에 관한 법률 시행령" in law_name and num_int in (2, 4):
            annex_tags.append(f"별표 {num_int}")

    diffs = []
    diff_root, _ = fetch_xml(BASE_SERVICE_URL, {
        "OC": LAW_API_OC,
        "target": "oldAndNew",
        "MST": mst,
        "type": "XML",
    })
    if diff_root is not None:
        olds = diff_root.findall(".//구조문목록/조문")
        news = diff_root.findall(".//신조문목록/조문")
        max_len = max(len(olds), len(news))
        for i in range(max_len):
            old_txt = get_full_text(olds[i]) if i < len(olds) else ""
            new_txt = get_full_text(news[i]) if i < len(news) else ""
            if old_txt == new_txt or (not old_txt and not new_txt):
                continue
            if is_noise_diff(old_txt) and is_noise_diff(new_txt):
                continue
            lines = (new_txt or old_txt).splitlines()
            first_line = lines[0][:60] if lines else ""
            diffs.append({
                "article": first_line if first_line else f"변경 조문 #{len(diffs) + 1}",
                "equipGroup": classify_equip_group(old_txt + " " + new_txt),
                "old": old_txt or "(신설)",
                "new": new_txt or "(삭제)",
            })

    return {
        "id": f"law-{mst}",
        "category": category,
        "title": law_name.strip(),
        "annexTags": annex_tags,
        "promulgationDate": prom_date,
        "effectiveDate": eff_date,
        "applyType": detect_apply_type(latest_addendum),
        "reason": reason[:1200],
        "diffs": diffs[:30],
        "addendum": latest_addendum[:2500] or "부칙 내용이 API 응답에 포함되어 있지 않습니다. 상단 원문보기를 확인하세요.",
        "sourceUrl": f"https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq={mst}",
    }


def fetch_admrul_detail(seq: str, name: str, prom_dt: str, eff_dt: str, cat: str) -> dict:
    body_root, _ = fetch_xml(BASE_SERVICE_URL, {
        "OC": LAW_API_OC,
        "target": "admrul",
        "ID": seq,
        "type": "XML",
    })
    addendum = ""
    reason = f"{name} 최신 발령본 — 상세 제·개정문은 원문보기에서 확인하세요."
    if body_root is not None:
        addendum = "\n".join(
            txt for el in body_root.findall(".//부칙내용") if (txt := get_full_text(el))
        )
        rev_reason = get_combined_text(body_root, [".//제개정이유내용", ".//개정이유내용"])
        if rev_reason:
            reason = rev_reason[:1200]

    return {
        "id": f"admrul-{seq}",
        "category": cat,
        "title": name.strip(),
        "annexTags": [],
        "promulgationDate": prom_dt,
        "effectiveDate": eff_dt,
        "applyType": detect_apply_type(addendum),
        "reason": reason,
        "diffs": [],
        "addendum": addendum[:2500] or "행정규칙 부칙은 상단 원문보기에서 확인하세요.",
        "sourceUrl": f"https://www.law.go.kr/LSW/admRulLsInfoP.do?admRulSeq={seq}",
    }


def law_sort_key(it: ET.Element) -> tuple[str, str, int]:
    eff = re.sub(r"\D", "", it.findtext("시행일자", "") or "")
    prom = re.sub(r"\D", "", it.findtext("공포일자", "") or "")
    mst_raw = re.sub(r"\D", "", it.findtext("법령일련번호", "") or "")
    return (eff, prom, int(mst_raw) if mst_raw else 0)


def fetch_confirmed_laws() -> tuple[list[dict], str]:
    if not LAW_API_OC:
        return [], "LAW_API_OC 시크릿 미설정"

    results = []
    api_status = "OK"

    law_targets = [
        ("소방시설 설치 및 관리에 관한 법률 시행령", "시행령 별표"),
        ("소방시설 설치 및 관리에 관한 법률", "기타 법령"),
        ("화재의 예방 및 안전관리에 관한 법률 시행령", "기타 법령"),
        ("소방시설공사업법 시행규칙", "기타 법령"),
    ]
    for q, cat in law_targets:
        root, status = fetch_xml(BASE_SEARCH_URL, {
            "OC": LAW_API_OC,
            "target": "law",
            "type": "XML",
            "query": q,
            "display": 20,
            "sort": "efdes",
        })
        if root is None:
            api_status = status
            continue

        items = root.findall("law")
        exact_matches = [it for it in items if norm_text(it.findtext("법령명한글")) == norm_text(q)]
        chosen = max(exact_matches, key=law_sort_key) if exact_matches else (items[0] if items else None)
        if chosen is not None:
            mst = chosen.findtext("법령일련번호")
            name = chosen.findtext("법령명한글", q)
            print(
                f"[법령 선택] {q} | 후보 {len(items)}건(정확일치 {len(exact_matches)}건) "
                f"→ MST={mst}, 공포={chosen.findtext('공포일자', '')}, 시행={chosen.findtext('시행일자', '')}"
            )
            if mst:
                detail = fetch_law_detail(mst, name, cat)
                if detail:
                    results.append(detail)

    for query, cat, limit in [("화재안전성능기준", "NFPC", 12), ("화재안전기술기준", "NFTC", 6)]:
        root, status = fetch_xml(BASE_SEARCH_URL, {
            "OC": LAW_API_OC,
            "target": "admrul",
            "type": "XML",
            "query": query,
            "display": limit,
            "sort": "efdes",
        })
        if root is None:
            if api_status == "OK":
                api_status = status
            continue

        for it in root.findall("admrul"):
            seq = it.findtext("행정규칙일련번호")
            name = it.findtext("행정규칙명", "")
            prom_dt = format_date(it.findtext("발령일자", ""))
            eff_dt = format_date(it.findtext("시행일자", ""))
            if seq and name:
                results.append(fetch_admrul_detail(seq, name, prom_dt, eff_dt, cat))

    return results, api_status


def make_stable_draft_id(notice_type: str, title: str) -> str:
    digest = hashlib.md5(f"{notice_type}|{title}".encode("utf-8")).hexdigest()[:12]
    return f"op-{digest}"


def looks_like_ministry(text: str, title: str) -> bool:
    c = (text or "").strip()
    if not c or len(c) > 45 or c == title:
        return False
    if title and title[:15] in c:
        return False
    if any(bad in c for bad in ("입법예고", "행정예고", "개정령안", "개정규칙안", "개정안", "제정안", "전부개정", "일부개정", "~")):
        return False
    if any(h in c for h in MINISTRY_HINTS):
        return True
    parts = [p.strip() for p in re.split(r"[,/]", c) if p.strip()]
    return bool(parts) and all(
        re.fullmatch(r"[가-힣·\s]{2,20}(?:부|청|처|위원회|연구원|학교|본부|기술원|공단)", p)
        and p not in ("일부", "전부", "정부", "규정", "원문", "첨부")
        for p in parts
    )


def pick_notice_table(soup: BeautifulSoup):
    best_table = None
    best_count = 0
    for tbl in soup.find_all("table"):
        rows = [r for r in tbl.select("tbody tr") if r.select_one("a[href]")]
        if not rows:
            rows = [r for r in tbl.select("tr") if r.select_one("td") and r.select_one("a[href]")]
        if len(rows) > best_count:
            best_count = len(rows)
            best_table = tbl
    return best_table


def parse_notice_rows(soup: BeautifulSoup, page_url: str, notice_type: str) -> tuple[list[dict], list[str]]:
    tbl = pick_notice_table(soup)
    if tbl is None:
        return [], []

    header_row = tbl.select_one("thead tr") or next((r for r in tbl.select("tr") if r.select("th")), None)
    headers = [th.get_text(" ", strip=True) for th in header_row.select("th")] if header_row else []
    col_map: dict[str, int] = {}
    for idx, h in enumerate(headers):
        h_clean = re.sub(r"\s+", "", h)
        if any(k in h_clean for k in ("소관", "부처", "기관", "담당", "공고")):
            col_map.setdefault("ministry", idx)
        elif any(k in h_clean for k in ("기간", "예고일", "접수")):
            col_map.setdefault("period", idx)
        elif any(k in h_clean for k in ("법령명", "제목", "안건", "예고명")):
            col_map.setdefault("title", idx)

    rows = tbl.select("tbody tr") or [r for r in tbl.select("tr") if r.select("td")]
    parsed = []
    for row in rows:
        link = row.select_one("a[href]")
        cols = [c.get_text(" ", strip=True) for c in row.select("td")]
        if not link or not cols:
            continue
        title = link.get_text(" ", strip=True)
        if not title or any(x in title for x in ("등록된", "없습니다", "검색결과")):
            continue

        href = (link.get("href") or "").strip()
        if not href or href.lower().startswith("javascript:"):
            full_url = page_url
        else:
            full_url = urljoin(page_url, href)

        ministry = "-"
        m_idx = col_map.get("ministry")
        if m_idx is not None and m_idx < len(cols):
            cand = cols[m_idx].strip()
            if cand and (not title or title[:15] not in cand) and len(cand) <= 60:
                ministry = cand
        if ministry == "-":
            ministry = next((c for c in cols if looks_like_ministry(c, title)), "-")

        period = "-"
        p_idx = col_map.get("period")
        if p_idx is not None and p_idx < len(cols):
            cand_p = cols[p_idx].strip()
            if "~" in cand_p or re.search(r"20\d{2}\s*[.\-/]", cand_p):
                period = cand_p
        if period == "-":
            period = next((c for c in cols if "~" in c or re.search(r"20\d{2}\s*[.\-/]", c)), "-")

        parsed.append({
            "id": make_stable_draft_id(notice_type, title),
            "type": notice_type,
            "title": title,
            "ministry": ministry,
            "period": period,
            "status": "의견수렴중",
            "summary": "국민참여입법센터에 등록된 소방 관련 예고안입니다. 미확정 단계이므로 원문 및 의견수렴 결과를 참고용으로 확인하세요.",
            "sourceUrl": full_url,
            "filterVer": FILTER_VER,
        })
    return parsed, headers


def discover_search_forms(soup: BeautifulSoup, base_url: str) -> tuple[list[dict], list[str], list[str]]:
    forms_info = []
    raw_inputs = []
    raw_selects = []
    seen = set()
    kw_hints = ("law", "word", "keyword", "search", "srch", "title", "nm", "q", "법령", "검색", "제목", "예고")

    for form in soup.find_all("form"):
        text_inputs = []
        for inp in form.find_all("input"):
            inp_type = (inp.get("type") or "text").lower()
            inp_name = (inp.get("name") or "").strip()
            if inp_type in ("text", "search") and inp_name:
                raw_inputs.append(inp_name)
                meta = " ".join([
                    inp_name,
                    inp.get("id") or "",
                    inp.get("placeholder") or "",
                    inp.get("title") or "",
                ]).lower()
                score = sum(1 for h in kw_hints if h in meta)
                text_inputs.append((score, inp_name))
        for sel in form.find_all("select"):
            s_name = (sel.get("name") or "").strip()
            if s_name:
                opts = [
                    f"{o.get('value', '')}={o.get_text(strip=True)[:10]}"
                    for o in sel.find_all("option")[:8]
                ]
                raw_selects.append(f"{s_name}({','.join(opts)})")

        if not text_inputs:
            continue
        text_inputs.sort(key=lambda x: x[0], reverse=True)
        best_score, best_name = text_inputs[0]
        if best_score == 0:
            continue

        action_raw = (form.get("action") or "").strip()
        if not action_raw or action_raw.startswith(("#", "javascript:")):
            action_url = base_url
        else:
            action_url = urljoin(base_url, action_raw)
        method = (form.get("method") or "get").lower()
        if method not in ("get", "post"):
            method = "get"

        base_params = {}
        for inp in form.find_all("input"):
            t = (inp.get("type") or "text").lower()
            n = (inp.get("name") or "").strip()
            if t == "hidden" and n and "page" not in n.lower():
                base_params[n] = inp.get("value") or ""
        for sel in form.find_all("select"):
            n = (sel.get("name") or "").strip()
            if not n:
                continue
            opt = sel.find("option", selected=True)
            if opt is not None:
                base_params[n] = opt.get("value", opt.get_text(strip=True))

        key = (action_url, method, best_name)
        if key in seen:
            continue
        seen.add(key)
        forms_info.append({
            "action": action_url,
            "method": method,
            "kw_param": best_name,
            "base_params": base_params,
        })
    return forms_info, sorted(set(raw_inputs)), raw_selects


def detect_page_param(soup: BeautifulSoup) -> str:
    for a in soup.select("a[href]"):
        m = re.search(r"[?&](pageIndex|pageNo|currentPage|pageNum|page)=\d+", a["href"])
        if m:
            return m.group(1)
    return "pageIndex"


def fetch_opinion_notices() -> tuple[list[dict], bool]:
    """시트 2: 국민참여입법센터 소방 관련 입법·행정예고 수집 및 2차 필터링"""
    notices = []
    seen_ids = set()
    seen_url_keys = set()
    any_success = False
    plain_admpp_titles: set[str] = set()

    def add_if_fire(rows: list[dict]) -> int:
        added = 0
        for item in rows:
            if not is_fire_notice(item["title"], item["ministry"]):
                continue
            url_key = extract_notice_url_key(item.get("sourceUrl", ""))
            if item["id"] in seen_ids or (url_key and url_key in seen_url_keys):
                continue
            seen_ids.add(item["id"])
            if url_key:
                seen_url_keys.add(url_key)
            notices.append(item)
            added += 1
        return added

    targets = [
        ("입법예고", "입법예고", "https://opinion.lawmaking.go.kr/gcom/ogLmPp", {}),
        ("행정예고", "행정예고", "https://opinion.lawmaking.go.kr/gcom/admPp", {}),
        ("행정예고(TYPE6)", "행정예고", "https://opinion.lawmaking.go.kr/gcom/admPp", {"announceType": "TYPE6"}),
    ]
    for label, notice_type, url, extra_params in targets:
        try:
            res = requests.get(url, params=extra_params or None, headers=HEADERS, timeout=12)
            res.raise_for_status()
            any_success = True
            soup = BeautifulSoup(res.text, "html.parser")
            base_rows, headers = parse_notice_rows(soup, url, notice_type)
            forms_info, raw_inputs, raw_selects = discover_search_forms(soup, url)
            matched_base = add_if_fire(base_rows)
            base_title_set = {r["title"] for r in base_rows}

            sample = f"{base_rows[0]['title'][:30]} ({base_rows[0]['ministry']})" if base_rows else "-"
            print(
                f"[입법센터 기본] {label} | 헤더: {headers} | 원본: {len(base_rows)}건 "
                f"| 필터통과: {matched_base}건 | 폼입력: {raw_inputs} | 셀렉트: {raw_selects} | 첫행: {sample}"
            )

            if label == "행정예고":
                plain_admpp_titles = set(base_title_set)
            elif extra_params and plain_admpp_titles and base_title_set == plain_admpp_titles:
                print(f"[입법센터 건너뜀] {label} 결과가 기본 행정예고 첫 페이지와 동일하여 중복 탐색 생략")
                continue

            # 1) 최신 2~10페이지 순회 (중복 페이지 나오면 즉시 중단)
            page_param = detect_page_param(soup)
            seen_titles = set(base_title_set)
            for page_no in range(2, 11):
                try:
                    p_params = {**extra_params, page_param: page_no}
                    p_res = requests.get(url, params=p_params, headers=HEADERS, timeout=12)
                    p_res.raise_for_status()
                    p_soup = BeautifulSoup(p_res.text, "html.parser")
                    p_rows, _ = parse_notice_rows(p_soup, url, notice_type)
                    new_titles = {r["title"] for r in p_rows} - seen_titles
                    if not new_titles:
                        break
                    seen_titles.update(new_titles)
                    add_if_fire(p_rows)
                except Exception as pe:
                    print(f"[입법센터 페이지 {page_no} 건너뜀] {label}: {pe}")
                    break

            # 2) 실제 검색 폼이 감지되면 소방 관련 키워드로 추가 검색 (키워드당 최대 3페이지)
            for form in forms_info[:1]:
                for kw in SEARCH_KEYWORDS:
                    try:
                        payload = dict(form["base_params"])
                        payload.update(extra_params)
                        payload[form["kw_param"]] = kw
                        s_seen_titles: set[str] = set()
                        kw_total_raw = 0
                        kw_total_added = 0
                        s_first = "-"

                        for s_page in range(1, 4):
                            req_data = dict(payload)
                            if s_page > 1:
                                req_data[page_param] = s_page
                            if form["method"] == "post":
                                s_res = requests.post(form["action"], data=req_data, headers=HEADERS, timeout=12)
                            else:
                                s_res = requests.get(form["action"], params=req_data, headers=HEADERS, timeout=12)
                            s_res.raise_for_status()
                            s_soup = BeautifulSoup(s_res.text, "html.parser")
                            s_rows, _ = parse_notice_rows(s_soup, form["action"], notice_type)
                            if s_page == 1 and s_rows:
                                s_first = f"{s_rows[0]['title'][:30]} ({s_rows[0]['ministry']})"
                            new_s_titles = {r["title"] for r in s_rows} - s_seen_titles
                            if not new_s_titles:
                                break
                            s_seen_titles.update(new_s_titles)
                            kw_total_raw += len(s_rows)
                            kw_total_added += add_if_fire(s_rows)
                            if len(s_rows) < 10:
                                break

                        print(
                            f"[입법센터 검색] {label} | {form['method'].upper()} {form['kw_param']}={kw} "
                            f"| 원본: {kw_total_raw}건 | 신규추가: {kw_total_added}건 | 첫행: {s_first}"
                        )
                    except Exception as se:
                        print(f"[입법센터 검색 실패] {label} ({kw}): {se}")

        except Exception as e:
            print(f"[입법센터 {label} 수집 참고] {e}")

    return notices[:100], any_success


def is_keepable_draft(item: dict) -> bool:
    if item.get("filterVer") == FILTER_VER:
        return is_fire_notice(item.get("title", ""), item.get("ministry", ""))
    return is_fire_title(item.get("title", ""))


def load_existing_data() -> dict:
    if not os.path.exists(DATA_FILE):
        return {}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[기존 data.json 로드 실패 — 새로 생성] {e}")
        return {}


def merge_with_archive(
    existing: dict,
    new_confirmed: list[dict],
    new_drafts: list[dict],
    draft_ok: bool,
    today_str: str,
) -> tuple[list[dict], list[dict], list[dict]]:
    prev_confirmed = existing.get("confirmedLaws", [])
    prev_drafts = existing.get("draftNotices", [])
    prev_archive = existing.get("archivedItems", [])

    # 일시적 API/크롤링 장애로 0건이 반환되면 기존 목록 보호 (기존 오수집 비소방 예고는 제외)
    final_confirmed = new_confirmed if new_confirmed else prev_confirmed
    final_drafts = new_drafts if draft_ok else [d for d in prev_drafts if is_keepable_draft(d)]

    # 최초 수집일 유지
    prev_seen_map = {
        item.get("id"): item.get("firstSeenAt")
        for item in (prev_confirmed + prev_drafts + prev_archive)
        if item.get("id") and item.get("firstSeenAt")
    }
    for item in final_confirmed + final_drafts:
        item["firstSeenAt"] = prev_seen_map.get(item["id"], today_str)

    current_confirmed_ids = {item["id"] for item in final_confirmed}
    current_draft_ids = {item["id"] for item in final_drafts}
    current_draft_titles = {item["title"] for item in final_drafts}

    newly_archived = []

    # 1) 시트 1(법제처 확정)에서 밀리거나 새 개정본으로 교체된 이전 이력 이동
    if new_confirmed:
        for old_item in prev_confirmed:
            if old_item.get("id") not in current_confirmed_ids:
                archived = dict(old_item)
                archived["originSheet"] = "법제처 확정"
                archived["archivedAt"] = today_str
                archived["archiveReason"] = "새 개정본 반영 또는 최신 목록 갱신으로 이동"
                newly_archived.append(archived)

    # 2) 시트 2(입법센터 예고)에서 기간 종료·목록 밀림으로 내려간 소방 관련 항목만 이동
    if draft_ok:
        for old_item in prev_drafts:
            if not is_keepable_draft(old_item):
                continue
            old_id = old_item.get("id", "")
            old_title = old_item.get("title", "")
            if old_id in current_draft_ids or old_title in current_draft_titles:
                continue
            archived = dict(old_item)
            archived["originSheet"] = "입법센터 예고"
            archived["archivedAt"] = today_str
            archived["archiveReason"] = "예고 기간 종료 또는 최신 목록에서 밀려 이동"
            archived["status"] = "목록 종료(아카이브)"
            newly_archived.append(archived)

    # 아카이브 중복 제거 (비소방 오수집 항목은 아카이브에서도 정리)
    merged_archive = []
    seen_archive_keys = set()
    for item in newly_archived + prev_archive:
        origin = item.get("originSheet", "법제처 확정")
        item_id = item.get("id", "")
        item_title = item.get("title", "")
        if origin == "법제처 확정" and item_id in current_confirmed_ids:
            continue
        if origin == "입법센터 예고":
            if not is_keepable_draft(item):
                continue
            if item_id in current_draft_ids or item_title in current_draft_titles:
                continue
        dedupe_key = (origin, item_id or item_title)
        if dedupe_key in seen_archive_keys:
            continue
        seen_archive_keys.add(dedupe_key)
        merged_archive.append(item)

    merged_archive.sort(key=lambda x: x.get("archivedAt", ""), reverse=True)
    return final_confirmed, final_drafts, merged_archive[:MAX_ARCHIVE_ITEMS]


def main():
    now = now_kst()
    today_str = now.strftime("%Y.%m.%d")
    existing = load_existing_data()

    new_confirmed, api_status = fetch_confirmed_laws()
    new_drafts, draft_ok = fetch_opinion_notices()

    final_confirmed, final_drafts, archived_items = merge_with_archive(
        existing, new_confirmed, new_drafts, draft_ok, today_str
    )

    payload = {
        "updatedAt": now.strftime("%Y.%m.%d %H:%M KST"),
        "apiStatus": api_status if new_confirmed else f"기존 데이터 유지 ({api_status})",
        "confirmedLaws": final_confirmed,
        "draftNotices": final_drafts,
        "archivedItems": archived_items,
    }
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(
        f"완료 | 상태: {payload['apiStatus']} | "
        f"확정: {len(final_confirmed)}건 | 예고: {len(final_drafts)}건 | 누적 아카이브: {len(archived_items)}건"
    )


if __name__ == "__main__":
    main()
