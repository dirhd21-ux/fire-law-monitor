import difflib
import hashlib
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

LAW_API_OC = os.environ.get("LAW_API_OC", "").strip()

BASE_SEARCH_URL = "https://www.law.go.kr/DRF/lawSearch.do"
BASE_SERVICE_URL = "https://www.law.go.kr/DRF/lawService.do"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; FireLawMonitor/2.6)"}
KST = timezone(timedelta(hours=9))
DATA_FILE = "data.json"
MAX_ARCHIVE_ITEMS = 500
MAX_DIRECT_DIFFS = 30
FILTER_VER = 4
DETAIL_VER = 10  # 2000자 절단 캐시 갱신용 (변경 주변 추출 반영)
DIFF_CONTEXT_LINES = 2
DIFF_MAX_CELL_CHARS = 3500
ADMPP_LOOKBACK_DAYS = 200

BUILDING_LAW_TARGETS = [
    ("건축물의 피난ㆍ방화구조 등의 기준에 관한 규칙", "피난·방화구조"),
    ("건축물의 설비기준 등에 관한 규칙", "설비기준"),
]

_THREAD_LOCAL = threading.local()

_ADMRUL_HEADING_RE = re.compile(
    r"^(제\s*\d+\s*조(?:\s*의\s*\d+)?|\d+(?:\.\d+){1,3})(?=\s+[가-힣(]|\(|$)"
)

_HISTORY_TAG_RE = re.compile(
    r"(?:<|\[)\s*(?:개정|신설|삭제|전문개정|전부개정|일부개정|본조신설|제목개정)[^>\]\n]{0,40}(?:>|\])"
)

FIRE_KEYWORDS = (
    "소방", "화재", "위험물", "다중이용업소", "화재안전성능기준", "화재안전기술기준",
    "NFPC", "NFTC", "119구조", "119구급", "119긴급",
    "소화설비", "소화기구", "간이소화용구", "소화약제", "자동소화장치",
    "옥내소화전", "옥외소화전", "스프링클러", "물분무", "미분무", "포소화",
    "이산화탄소소화", "할론소화", "할로겐화물", "불활성기체", "청정소화",
    "분말소화", "고체에어로졸",
    "경보설비", "비상경보", "단독경보형", "자동화재탐지", "시각경보",
    "비상방송", "자동화재속보", "누전경보", "가스누설경보",
    "피난기구", "피난구조", "인명구조기구", "완강기", "유도등", "유도표지",
    "피난유도선", "비상조명등",
    "소화용수", "제연설비", "제연경계", "배연설비", "연결송수관", "연결살수",
    "비상콘센트", "무선통신보조",
    "방염", "방화문", "방화셔터", "방화구획",
)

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


def log(msg: str) -> None:
    print(f"[{now_kst().strftime('%H:%M:%S')}] {msg}", flush=True)


def get_session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(HEADERS)
        _THREAD_LOCAL.session = sess
    return sess


def http_get(
    url: str,
    params: dict | None = None,
    timeout: tuple[int, int] | int = (15, 25),
    retries: int = 1,
) -> requests.Response:
    last_err = None
    sess = get_session()
    if isinstance(timeout, tuple):
        timeout = (max(timeout[0], 15), max(timeout[1], 25))
    else:
        timeout = max(timeout, 25)
    retries = max(retries, 1)
    for attempt in range(retries + 1):
        try:
            res = sess.get(url, params=params, timeout=timeout)
            res.raise_for_status()
            return res
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5)
    raise last_err


def format_date(yyyymmdd: str) -> str:
    digits = re.sub(r"\D", "", yyyymmdd or "")
    if len(digits) == 8:
        return f"{digits[:4]}.{digits[4:6]}.{digits[6:8]}"
    return yyyymmdd.strip() if yyyymmdd else "-"


def norm_text(s: str | None) -> str:
    return re.sub(r"[\sㆍ·]+", "", (s or "")).lower()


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


def normalize_for_diff(text: str) -> str:
    stripped = _HISTORY_TAG_RE.sub("", clean_text(text))
    return re.sub(r"\s+", "", stripped).strip()


def normalize_line_for_match(line: str) -> str:
    stripped = _HISTORY_TAG_RE.sub("", clean_text(line))
    return re.sub(r"\s+", "", stripped).strip()


def extract_latest_addendum_block(text: str) -> str:
    if not text:
        return ""
    parts = [p.strip() for p in re.split(r"(?m)(?=^\s*부칙\b)", text) if p.strip()]
    return parts[-1] if parts else text


def detect_apply_type(latest_addendum_text: str) -> str:
    if not latest_addendum_text:
        return "즉시적용"
    if any(
        k in latest_addendum_text
        for k in ("소급", "기존 특정소방대상물", "이미 설치된", "종전의 특정소방대상물", "설치되어 있는")
    ):
        return "소급적용"
    if (
        "유예" in latest_addendum_text
        or re.search(r"(?:시행일|공포일|발령일).{0,25}\d+\s*(?:년|개월)\s*이내", latest_addendum_text)
        or re.search(r"\d+\s*(?:년|개월)\s*이내(?:에|까지).{0,20}(?:설치|보완|갖추|적합|교체)", latest_addendum_text)
    ):
        return "유예기간"
    return "즉시적용"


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


def has_ancestor(elem: ET.Element, parent_map: dict[ET.Element, ET.Element], tags: set[str]) -> bool:
    cur = parent_map.get(elem)
    while cur is not None:
        if cur.tag in tags:
            return True
        cur = parent_map.get(cur)
    return False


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
    stripped = re.sub(r"\s+", "", _HISTORY_TAG_RE.sub("", text or ""))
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


def fetch_xml(
    url: str,
    params: dict,
    timeout: tuple[int, int] | int = (6, 15),
    retries: int = 1,
) -> tuple[ET.Element | None, str]:
    try:
        res = http_get(url, params=params, timeout=timeout, retries=retries)
        text = res.text.strip()
        if "<html" in text.lower() or ("인증" in text[:300] and "<" not in text[:50]):
            return None, "인증 오류"
        root = ET.fromstring(res.content)
        err_msg = root.findtext(".//msg") or root.findtext(".//error")
        if err_msg:
            return None, f"응답 메시지: {err_msg}"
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


def extract_law_articles(body_root: ET.Element) -> list[tuple[str, str, str]]:
    articles: list[tuple[str, str, str]] = []
    for unit in body_root.findall(".//조문단위"):
        kind = (unit.findtext("조문여부") or "").strip()
        if kind == "전문":
            continue
        jo_no = (unit.findtext("조문번호") or "").strip()
        jo_sub = (unit.findtext("조문가지번호") or "").strip()
        jo_title = (unit.findtext("조문제목") or "").strip()

        lines: list[str] = []
        jo_txt = get_full_text(unit.find("조문내용"))
        if jo_txt:
            lines.append(jo_txt)
        for hang in unit.findall("항"):
            hang_txt = get_full_text(hang.find("항내용"))
            if hang_txt:
                lines.append(hang_txt)
            for ho in hang.findall("호"):
                ho_txt = get_full_text(ho.find("호내용"))
                if ho_txt:
                    lines.append(ho_txt)
                for mok in ho.findall("목"):
                    mok_txt = get_full_text(mok.find("목내용"))
                    if mok_txt:
                        lines.append(mok_txt)
        for ho in unit.findall("호"):
            ho_txt = get_full_text(ho.find("호내용"))
            if ho_txt:
                lines.append(ho_txt)
            for mok in ho.findall("목"):
                mok_txt = get_full_text(mok.find("목내용"))
                if mok_txt:
                    lines.append(mok_txt)

        full_body = clean_text("\n".join(lines))
        if not full_body:
            continue

        if jo_no:
            key = f"제{jo_no}조의{jo_sub}" if (jo_sub and jo_sub != "0") else f"제{jo_no}조"
            header = f"{key}({jo_title})" if jo_title else key
        else:
            first_line = full_body.splitlines()[0][:60]
            m = re.match(r"^(제\s*\d+\s*조(?:\s*의\s*\d+)?)", first_line)
            key = re.sub(r"\s+", "", m.group(1)) if m else first_line[:30]
            header = first_line

        articles.append((key, header, full_body))
    return articles


def extract_admrul_sections(body_root: ET.Element) -> list[tuple[str, str, str]]:
    parent_map = {child: parent for parent in body_root.iter() for child in parent}
    skip_tags = {"부칙", "별표", "별지", "서식", "개정이유", "제개정이유"}
    raw_lines: list[str] = []

    for el in body_root.findall(".//조문내용"):
        if has_ancestor(el, parent_map, skip_tags):
            continue
        txt = get_full_text(el)
        if txt:
            raw_lines.extend(line.strip() for line in txt.splitlines() if line.strip())

    if not raw_lines:
        for el in body_root.findall(".//본문"):
            if has_ancestor(el, parent_map, skip_tags):
                continue
            txt = get_full_text(el)
            if txt:
                raw_lines.extend(line.strip() for line in txt.splitlines() if line.strip())

    sections: list[tuple[str, str, str]] = []
    cur_key = ""
    cur_header = ""
    cur_lines: list[str] = []

    for line in raw_lines:
        m = _ADMRUL_HEADING_RE.match(line)
        if m:
            if cur_key and cur_lines:
                sections.append((cur_key, cur_header, "\n".join(cur_lines)))
            cur_key = re.sub(r"\s+", "", m.group(1))
            cur_header = line[:60]
            cur_lines = [line]
        elif cur_key:
            cur_lines.append(line)

    if cur_key and cur_lines:
        sections.append((cur_key, cur_header, "\n".join(cur_lines)))

    if not sections and raw_lines:
        joined = "\n".join(raw_lines)
        if len(joined) <= 8000:
            sections.append(("본문", "행정규칙 본문", joined))

    return sections


def extract_admrul_addendum_fallback(body_root: ET.Element) -> str:
    all_lines: list[str] = []
    for el in body_root.findall(".//조문내용"):
        txt = get_full_text(el)
        if txt:
            all_lines.extend(line.strip() for line in txt.splitlines() if line.strip())

    joined_all = "\n".join(all_lines)
    m_부칙 = re.search(r"(?m)(^\s*부\s*칙\b[\s\S]*)$", joined_all)
    if m_부칙:
        cand = m_부칙.group(1).strip()
        if len(cand) >= 10:
            return cand

    secs = extract_admrul_sections(body_root)
    sec_13 = [body for key, _, body in secs if key == "1.3" or key.startswith("1.3.")]
    if sec_13:
        return "\n".join(sec_13)

    return ""


def extract_changed_neighborhood(old_body: str, new_body: str, context: int = DIFF_CONTEXT_LINES) -> tuple[str, str]:
    old_lines = [ln.strip() for ln in clean_text(old_body).splitlines() if ln.strip()]
    new_lines = [ln.strip() for ln in clean_text(new_body).splitlines() if ln.strip()]

    old_norm = [normalize_line_for_match(ln) for ln in old_lines]
    new_norm = [normalize_line_for_match(ln) for ln in new_lines]

    matcher = difflib.SequenceMatcher(None, old_norm, new_norm, autojunk=False)
    old_keep: set[int] = set()
    new_keep: set[int] = set()
    has_change = False

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        has_change = True
        for k in range(max(0, i1 - context), min(len(old_lines), i2 + context)):
            old_keep.add(k)
        for k in range(max(0, j1 - context), min(len(new_lines), j2 + context)):
            new_keep.add(k)

    if not has_change:
        return "", ""

    def collect(lines: list[str], keep: set[int]) -> str:
        if not keep:
            return ""
        sorted_idx = sorted(keep)
        chunks: list[str] = []
        prev_i = -1
        for i in sorted_idx:
            if prev_i != -1 and i > prev_i + 1:
                chunks.append("...")
            chunks.append(lines[i])
            prev_i = i
        out = "\n".join(chunks)
        if len(out) > DIFF_MAX_CELL_CHARS:
            out = out[:DIFF_MAX_CELL_CHARS].rsplit("\n", 1)[0] + "\n... (이하 원문 참고)"
        return out

    return collect(old_lines, old_keep), collect(new_lines, new_keep)


def build_direct_diffs(
    old_sections: list[tuple[str, str, str]],
    new_sections: list[tuple[str, str, str]],
    max_items: int = MAX_DIRECT_DIFFS,
) -> list[dict]:
    def merge_sections(sections: list[tuple[str, str, str]]) -> dict[str, tuple[str, str]]:
        merged: dict[str, tuple[str, str]] = {}
        for key, header, body in sections:
            clean_body = (body or "").strip()
            if key in merged:
                prev_header, prev_body = merged[key]
                if clean_body and clean_body not in prev_body:
                    joined = f"{prev_body}\n{clean_body}".strip() if prev_body else clean_body
                else:
                    joined = prev_body
                merged[key] = (prev_header or header, joined)
            else:
                merged[key] = (header, clean_body)
        return merged

    old_map = merge_sections(old_sections)
    new_map = merge_sections(new_sections)

    def clip_cell(txt: str) -> str:
        if len(txt) <= DIFF_MAX_CELL_CHARS:
            return txt
        clipped = txt[:DIFF_MAX_CELL_CHARS].rsplit("\n", 1)[0].strip()
        return (clipped or txt[:DIFF_MAX_CELL_CHARS]) + "\n... (이하 원문 참고)"

    diffs: list[dict] = []
    seen_keys: set[str] = set()

    for key, (new_header, new_body) in new_map.items():
        seen_keys.add(key)
        if key not in old_map:
            if not new_body or is_noise_diff(new_body):
                continue
            diffs.append({
                "article": (new_header or key)[:60],
                "equipGroup": classify_equip_group(f"{new_header} {new_body}"),
                "old": "(신설)",
                "new": clip_cell(new_body),
            })
        else:
            old_header, old_body = old_map[key]
            if normalize_for_diff(old_body) == normalize_for_diff(new_body):
                continue
            if is_noise_diff(old_body) and is_noise_diff(new_body):
                continue
            old_snip, new_snip = extract_changed_neighborhood(old_body, new_body)
            final_old = (old_snip or old_body or "").strip()
            final_new = (new_snip or new_body or "").strip()
            if not final_old and not final_new:
                continue
            diffs.append({
                "article": (new_header or old_header or key)[:60],
                "equipGroup": classify_equip_group(f"{old_header} {old_body} {new_body}"),
                "old": clip_cell(final_old) if final_old else "(신설)",
                "new": clip_cell(final_new) if final_new else "(삭제)",
            })
        if len(diffs) >= max_items:
            return diffs

    for key, (old_header, old_body) in old_map.items():
        if key in seen_keys:
            continue
        if not old_body or is_noise_diff(old_body):
            continue
        diffs.append({
            "article": (old_header or key)[:60],
            "equipGroup": classify_equip_group(f"{old_header} {old_body}"),
            "old": clip_cell(old_body),
            "new": "(삭제)",
        })
        if len(diffs) >= max_items:
            break

    return diffs


def law_sort_key(it: ET.Element) -> tuple[str, str, int]:
    eff = re.sub(r"\D", "", it.findtext("시행일자", "") or "")
    prom = re.sub(r"\D", "", it.findtext("공포일자", "") or "")
    mst_raw = re.sub(r"\D", "", it.findtext("법령일련번호", "") or "")
    return (eff, prom, int(mst_raw) if mst_raw else 0)


def admrul_sort_key(it: ET.Element) -> tuple[int, str, str, int]:
    status_txt = (it.findtext("현행연혁구분") or "").strip()
    rev_txt = (it.findtext("제개정구분명") or "").strip()
    if "폐지" in rev_txt or "연혁" in status_txt:
        status_rank = 0
    elif any(k in status_txt for k in ("시행예정", "현행")):
        status_rank = 2
    else:
        status_rank = 1
    eff = re.sub(r"\D", "", it.findtext("시행일자", "") or "")
    prom = re.sub(r"\D", "", it.findtext("발령일자", "") or "")
    seq_raw = re.sub(r"\D", "", it.findtext("행정규칙일련번호", "") or "")
    return (status_rank, eff, prom, int(seq_raw) if seq_raw else 0)


def admrul_date_key(it: ET.Element) -> tuple[str, str, int]:
    eff = re.sub(r"\D", "", it.findtext("시행일자", "") or "")
    prom = re.sub(r"\D", "", it.findtext("발령일자", "") or "")
    seq_raw = re.sub(r"\D", "", it.findtext("행정규칙일련번호", "") or "")
    return (eff, prom, int(seq_raw) if seq_raw else 0)


def find_prev_law_mst(
    q: str,
    chosen: ET.Element,
    same_name_items: list[ET.Element],
    existing_history: list[dict],
) -> tuple[str, str]:
    cur_mst = (chosen.findtext("법령일련번호") or "").strip()
    cur_key = law_sort_key(chosen)
    q_norm = norm_text(q)

    older = [
        it for it in same_name_items
        if (it.findtext("법령일련번호") or "").strip() != cur_mst
        and law_sort_key(it) < cur_key
    ]
    if older:
        prev = max(older, key=law_sort_key)
        return (prev.findtext("법령일련번호") or "").strip(), format_date(prev.findtext("시행일자", ""))

    for nw_val in ("2", "3", "1"):
        hist_root, _ = fetch_xml(
            BASE_SEARCH_URL,
            {
                "OC": LAW_API_OC,
                "target": "law",
                "type": "XML",
                "query": q,
                "nw": nw_val,
                "display": 30,
                "sort": "efdes",
            },
            timeout=(6, 12),
            retries=0,
        )
        if hist_root is None:
            continue
        hist_exact = [
            it for it in hist_root.findall("law")
            if norm_text(it.findtext("법령명한글")) == q_norm
            and (it.findtext("법령일련번호") or "").strip() != cur_mst
            and law_sort_key(it) < cur_key
        ]
        if hist_exact:
            prev = max(hist_exact, key=law_sort_key)
            return (prev.findtext("법령일련번호") or "").strip(), format_date(prev.findtext("시행일자", ""))

    hist_local = []
    for item in existing_history:
        item_id = item.get("id", "")
        if not item_id.startswith("law-") or norm_text(item.get("title")) != q_norm:
            continue
        old_mst = item_id.replace("law-", "", 1).strip()
        if not old_mst or old_mst == cur_mst:
            continue
        old_key = (
            re.sub(r"\D", "", item.get("effectiveDate", "")),
            re.sub(r"\D", "", item.get("promulgationDate", "")),
            int(old_mst) if old_mst.isdigit() else 0,
        )
        if old_key < cur_key:
            hist_local.append((old_key, old_mst, item.get("effectiveDate", "-")))
    if hist_local:
        _, old_mst, old_eff = max(hist_local, key=lambda x: x[0])
        return old_mst, old_eff

    return "", ""


def find_prev_admrul_from_history(
    cur_name: str,
    cur_seq: str,
    cur_sort: tuple[str, str, int],
    existing_history: list[dict],
) -> tuple[str, str]:
    cur_norm = norm_text(cur_name)

    for nw_val in ("2", "3", "1"):
        hist_root, _ = fetch_xml(
            BASE_SEARCH_URL,
            {
                "OC": LAW_API_OC,
                "target": "admrul",
                "type": "XML",
                "query": cur_name,
                "search": 1,
                "nw": nw_val,
                "display": 30,
                "sort": "efdes",
            },
            timeout=(6, 12),
            retries=0,
        )
        if hist_root is None:
            continue
        cands = []
        for it in hist_root.findall("admrul"):
            name = (it.findtext("행정규칙명") or "").strip()
            seq = (it.findtext("행정규칙일련번호") or "").strip()
            if not seq or seq == cur_seq or norm_text(name) != cur_norm:
                continue
            key = admrul_date_key(it)
            if key < cur_sort:
                cands.append((key, seq, format_date(it.findtext("발령일자", ""))))
        if cands:
            _, seq, prom = max(cands, key=lambda x: x[0])
            return seq, prom

    local = []
    for item in existing_history:
        item_id = item.get("id", "")
        if not item_id.startswith("admrul-") or norm_text(item.get("title")) != cur_norm:
            continue
        old_seq = item_id.replace("admrul-", "", 1).strip()
        if not old_seq or old_seq == cur_seq:
            continue
        old_key = (
            re.sub(r"\D", "", item.get("effectiveDate", "")),
            re.sub(r"\D", "", item.get("promulgationDate", "")),
            int(re.sub(r"\D", "", old_seq)) if re.sub(r"\D", "", old_seq) else 0,
        )
        if old_key < cur_sort:
            local.append((old_key, old_seq, item.get("promulgationDate", "-")))
    if local:
        _, old_seq, old_prom = max(local, key=lambda x: x[0])
        return old_seq, old_prom

    return "", ""


def extract_annex_links(body_root: ET.Element, law_name: str) -> tuple[list[str], list[dict]]:
    annex_tags = []
    annex_links = []
    if "소방시설 설치 및 관리에 관한 법률 시행령" not in law_name:
        return annex_tags, annex_links

    for annex in body_root.findall(".//별표단위"):
        num_raw = (annex.findtext("별표번호") or "").strip()
        num_digits = re.sub(r"\D", "", num_raw)
        num_int = int(num_digits) if num_digits else -1
        if num_int not in (2, 4):
            continue
        label = f"별표 {num_int}"
        if label not in annex_tags:
            annex_tags.append(label)

        file_url = ""
        for tag in ("별표PDF파일링크", "별표HWP파일링크", "별표서식PDF파일링크", "별표서식파일링크"):
            val = (annex.findtext(tag) or "").strip()
            if val:
                file_url = val
                break
        if file_url and not file_url.startswith("http"):
            file_url = f"https://www.law.go.kr{file_url}"
        if file_url:
            annex_links.append({
                "label": label,
                "title": (annex.findtext("별표제목") or label).strip(),
                "url": file_url,
            })
    return annex_tags, annex_links


def fetch_law_detail(
    mst: str,
    fallback_name: str,
    category: str,
    prev_mst: str = "",
    prev_eff_label: str = "",
) -> dict | None:
    t0 = time.monotonic()
    body_root, status = fetch_xml(BASE_SERVICE_URL, {
        "OC": LAW_API_OC,
        "target": "law",
        "MST": mst,
        "type": "XML",
    })
    if body_root is None:
        log(f"[본문 조회 실패] {fallback_name} ({time.monotonic() - t0:.1f}s): {status}")
        return None

    basic = body_root.find("기본정보")
    law_name = (basic.findtext("법령명_한글") if basic is not None else None) or fallback_name
    prom_raw = basic.findtext("공포일자", "") if basic is not None else ""
    prom_digits = re.sub(r"\D", "", prom_raw or "")
    prom_date = format_date(prom_raw)
    eff_date = format_date(basic.findtext("시행일자", "") if basic is not None else "")
    rev_type = (basic.findtext("제개정구분") if basic is not None else "") or "개정"

    reason = get_combined_text(body_root, [".//제개정이유내용", ".//개정이유내용", ".//제개정이유"])
    if not reason:
        reason = f"{law_name} ({rev_type}) — 상세 개정이유는 국가법령정보센터 원문에서 확인하세요."

    latest_addendum = pick_latest_addendum(body_root, prom_digits)
    annex_tags, annex_links = extract_annex_links(body_root, law_name)

    diffs = []
    diff_source = "none"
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
            if normalize_for_diff(old_txt) == normalize_for_diff(new_txt) or (not old_txt and not new_txt):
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
        if diffs:
            diff_source = "oldAndNew"

    if not diffs and prev_mst:
        prev_root, p_status = fetch_xml(BASE_SERVICE_URL, {
            "OC": LAW_API_OC,
            "target": "law",
            "MST": prev_mst,
            "type": "XML",
        })
        if prev_root is not None:
            old_arts = extract_law_articles(prev_root)
            new_arts = extract_law_articles(body_root)
            direct = build_direct_diffs(old_arts, new_arts, MAX_DIRECT_DIFFS)
            if direct:
                diffs = direct
                diff_source = "directCompare"
            log(
                f"[법령 직접비교] {law_name} | 직전본 MST={prev_mst}({prev_eff_label}) "
                f"| 조문 {len(old_arts)}→{len(new_arts)} | 변경 {len(direct)}건"
            )
        else:
            log(f"[법령 직접비교 실패] {law_name} | 직전본 MST={prev_mst}: {p_status}")

    apply_type = detect_apply_type(extract_latest_addendum_block(latest_addendum))
    log(f"[법령 상세 완료] {law_name} | 방식={diff_source} | diffs={len(diffs)}건 | 적용={apply_type} | 별표파일={len(annex_links)}건 ({time.monotonic() - t0:.1f}s)")
    return {
        "id": f"law-{mst}",
        "category": category,
        "title": law_name.strip(),
        "revType": rev_type.strip(),
        "annexTags": annex_tags,
        "annexLinks": annex_links,
        "promulgationDate": prom_date,
        "effectiveDate": eff_date,
        "applyType": apply_type,
        "reason": reason[:1200],
        "diffs": diffs[:MAX_DIRECT_DIFFS],
        "diffSource": diff_source,
        "prevVersion": prev_eff_label if (diff_source == "directCompare" and prev_eff_label) else "",
        "addendum": latest_addendum[:2500] or "부칙 원문은 상단 원문 보기에서 확인하세요.",
        "sourceUrl": f"https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq={mst}",
        "detailVer": DETAIL_VER,
    }


def fetch_admrul_detail(
    seq: str,
    name: str,
    prom_dt: str,
    eff_dt: str,
    cat: str,
    cur_date_key: tuple[str, str, int],
    prev_seq_hint: str,
    prev_prom_hint: str,
    existing_history: list[dict],
) -> dict:
    body_root, _ = fetch_xml(
        BASE_SERVICE_URL,
        {
            "OC": LAW_API_OC,
            "target": "admrul",
            "ID": seq,
            "type": "XML",
        },
        timeout=(6, 12),
        retries=0,
    )
    addendum = ""
    reason = f"{name} 최신 발령본 — 상세 제·개정문은 원문 보기에서 확인하세요."
    rev_type = ""
    diffs: list[dict] = []
    diff_source = "none"
    used_prev_seq = prev_seq_hint
    used_prev_prom = prev_prom_hint

    if body_root is not None:
        rev_type = (body_root.findtext(".//제개정구분명") or body_root.findtext(".//제개정구분") or "").strip()
        addendum = "\n".join(
            txt for el in body_root.findall(".//부칙내용") if (txt := get_full_text(el))
        )
        if not addendum:
            addendum = "\n".join(
                txt for el in body_root.findall(".//부칙/조문내용") if (txt := get_full_text(el))
            )
        if not addendum:
            addendum = extract_admrul_addendum_fallback(body_root)

        rev_reason = get_combined_text(body_root, [".//제개정이유내용", ".//개정이유내용", ".//제개정이유"])
        if rev_reason:
            reason = rev_reason[:1200]
        if prom_dt == "-":
            prom_dt = format_date(body_root.findtext(".//발령일자", ""))
        if eff_dt == "-":
            eff_dt = format_date(body_root.findtext(".//시행일자", ""))

        if not used_prev_seq:
            used_prev_seq, used_prev_prom = find_prev_admrul_from_history(
                name, seq, cur_date_key, existing_history
            )

        if used_prev_seq:
            prev_root, _ = fetch_xml(
                BASE_SERVICE_URL,
                {
                    "OC": LAW_API_OC,
                    "target": "admrul",
                    "ID": used_prev_seq,
                    "type": "XML",
                },
                timeout=(6, 12),
                retries=0,
            )
            if prev_root is not None:
                old_secs = extract_admrul_sections(prev_root)
                new_secs = extract_admrul_sections(body_root)
                direct = build_direct_diffs(old_secs, new_secs, MAX_DIRECT_DIFFS)
                if direct:
                    diffs = direct
                    diff_source = "directCompare"

    latest_add_block = extract_latest_addendum_block(addendum)
    return {
        "id": f"admrul-{seq}",
        "category": cat,
        "title": name.strip(),
        "revType": rev_type,
        "annexTags": [],
        "annexLinks": [],
        "promulgationDate": prom_dt,
        "effectiveDate": eff_dt,
        "applyType": detect_apply_type(latest_add_block),
        "reason": reason,
        "diffs": diffs,
        "diffSource": diff_source,
        "prevSeq": used_prev_seq,
        "prevVersion": used_prev_prom if (diff_source == "directCompare" and used_prev_prom) else "",
        "addendum": addendum[:2500] or "행정규칙 부칙은 상단 원문 보기에서 확인하세요.",
        "sourceUrl": f"https://www.law.go.kr/LSW/admRulLsInfoP.do?admRulSeq={seq}",
        "detailVer": DETAIL_VER if body_root is not None else 0,
    }


def fetch_admrul_category_all(
    queries: tuple[str, ...],
    cat: str,
    title_keywords: tuple[str, ...],
    cached_by_id: dict[str, dict],
    existing_history: list[dict],
) -> tuple[list[dict], bool, str]:
    grouped: dict[str, dict[str, ET.Element]] = {}
    any_ok = False
    last_err = "OK"

    for query in queries:
        page = 1
        display = 100
        while page <= 10:
            t_p = time.monotonic()
            root, status = fetch_xml(
                BASE_SEARCH_URL,
                {
                    "OC": LAW_API_OC,
                    "target": "admrul",
                    "type": "XML",
                    "query": query,
                    "search": 1,
                    "display": display,
                    "page": page,
                    "sort": "efdes",
                },
                timeout=(6, 15),
                retries=1,
            )
            if root is None:
                last_err = status
                log(f"[행정규칙 검색 실패] {cat} ({query}, p{page}) ({time.monotonic() - t_p:.1f}s): {status}")
                break

            any_ok = True
            items = root.findall("admrul")
            total_raw = re.sub(r"\D", "", root.findtext(".//totalCnt", "") or "")
            total_cnt = int(total_raw) if total_raw else len(items)
            log(f"[행정규칙 검색] {cat} ({query}, p{page}) | {len(items)}건 / totalCnt={total_cnt} ({time.monotonic() - t_p:.1f}s)")
            if not items:
                break

            for it in items:
                name = (it.findtext("행정규칙명") or "").strip()
                seq = (it.findtext("행정규칙일련번호") or "").strip()
                if not seq or not name:
                    continue
                name_low = name.lower()
                if not any(kw.lower() in name_low for kw in title_keywords):
                    continue
                rule_id = (it.findtext("행정규칙ID") or "").strip()
                group_key = f"id:{rule_id}" if rule_id else f"nm:{norm_text(name)}"
                grouped.setdefault(group_key, {})[seq] = it

            if page * display >= total_cnt or len(items) < display:
                break
            page += 1

    if not any_ok:
        return [], False, last_err

    selected: list[tuple[ET.Element, str, str]] = []
    skipped_history = 0
    for seq_map in grouped.values():
        versions = sorted(seq_map.values(), key=admrul_sort_key, reverse=True)
        chosen = versions[0]
        rank, _, _, _ = admrul_sort_key(chosen)
        if rank == 0:
            skipped_history += 1
            continue

        cur_seq = (chosen.findtext("행정규칙일련번호") or "").strip()
        cur_dk = admrul_date_key(chosen)
        older = [
            v for v in versions[1:]
            if (v.findtext("행정규칙일련번호") or "").strip() != cur_seq
            and admrul_date_key(v) < cur_dk
        ]
        prev_seq = ""
        prev_prom = ""
        if older:
            prev_it = max(older, key=admrul_date_key)
            prev_seq = (prev_it.findtext("행정규칙일련번호") or "").strip()
            prev_prom = format_date(prev_it.findtext("발령일자", ""))
        selected.append((chosen, prev_seq, prev_prom))

    selected.sort(
        key=lambda tup: (
            re.sub(r"\D", "", tup[0].findtext("시행일자", "") or ""),
            re.sub(r"\D", "", tup[0].findtext("발령일자", "") or ""),
            tup[0].findtext("행정규칙명", ""),
        ),
        reverse=True,
    )

    slot_results: dict[int, dict] = {}
    to_fetch: list[tuple[int, str, str, str, str, tuple[str, str, int], str, str]] = []
    reused_cnt = 0

    for idx, (it, prev_seq, prev_prom) in enumerate(selected):
        seq = (it.findtext("행정규칙일련번호") or "").strip()
        name = (it.findtext("행정규칙명") or "").strip()
        prom_dt = format_date(it.findtext("발령일자", ""))
        eff_dt = format_date(it.findtext("시행일자", ""))
        cur_dk = admrul_date_key(it)
        item_id = f"admrul-{seq}"

        cached = cached_by_id.get(item_id)
        cache_ok = (
            cached is not None
            and cached.get("detailVer") == DETAIL_VER
            and cached.get("promulgationDate") == prom_dt
            and cached.get("effectiveDate") == eff_dt
            and (not prev_seq or (cached.get("prevSeq") or "") == prev_seq)
        )
        if cache_ok:
            reused_cnt += 1
            slot_results[idx] = {**cached, "category": cat, "title": name}
        else:
            to_fetch.append((idx, seq, name, prom_dt, eff_dt, cur_dk, prev_seq, prev_prom))

    if to_fetch:
        t_d = time.monotonic()
        log(f"[행정규칙 상세·비교 시작] {cat} | 대상 {len(to_fetch)}건 (병렬 3개, 캐시 {reused_cnt}건)")
        with ThreadPoolExecutor(max_workers=3) as ex:
            future_map = {
                ex.submit(
                    fetch_admrul_detail,
                    seq, name, prom_dt, eff_dt, cat, cur_dk, prev_seq, prev_prom, existing_history
                ): idx
                for idx, seq, name, prom_dt, eff_dt, cur_dk, prev_seq, prev_prom in to_fetch
            }
            done = 0
            for fut in as_completed(future_map):
                idx = future_map[fut]
                slot_results[idx] = fut.result()
                done += 1
                if done % 10 == 0 or done == len(to_fetch):
                    log(f"[행정규칙 진행] {cat} | {done}/{len(to_fetch)}건 ({time.monotonic() - t_d:.1f}s)")

    items_out = [slot_results[i] for i in range(len(selected))]
    ok_detail_cnt = sum(1 for x in items_out if x.get("detailVer") == DETAIL_VER)
    with_diff_cnt = sum(1 for x in items_out if x.get("diffs"))
    log(
        f"[행정규칙 전체수집] {cat} | 최종: {len(items_out)}건 "
        f"(신규조회 {len(to_fetch)}건 / 캐시 {reused_cnt}건 / 상세성공 {ok_detail_cnt}건 "
        f"/ 비교표생성 {with_diff_cnt}건 / 연혁·폐지 제외 {skipped_history}건)"
    )
    return items_out, True, last_err


def fetch_confirmed_laws(
    existing_confirmed: list[dict],
    existing_archive: list[dict],
) -> tuple[list[dict], str, set[str]]:
    if not LAW_API_OC:
        return [], "LAW_API_OC 환경변수 미설정", set()

    t_all = time.monotonic()
    cached_by_id = {item["id"]: item for item in existing_confirmed if item.get("id")}
    existing_history = existing_confirmed + existing_archive
    results = []
    api_status = "OK"
    ok_categories: set[str] = set()

    law_targets = [
        ("소방시설 설치 및 관리에 관한 법률 시행령", "시행령 별표"),
        ("소방시설 설치 및 관리에 관한 법률", "기타 법령"),
        ("화재의 예방 및 안전관리에 관한 법률 시행령", "기타 법령"),
        ("소방시설공사업법 시행규칙", "기타 법령"),
    ]
    law_expected_by_cat: dict[str, int] = {}
    law_ok_by_cat: dict[str, int] = {}
    for _, cat in law_targets:
        law_expected_by_cat[cat] = law_expected_by_cat.get(cat, 0) + 1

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
            log(f"[법령 검색 실패] {q}: {status}")
            continue

        items = root.findall("law")
        exact_matches = [it for it in items if norm_text(it.findtext("법령명한글")) == norm_text(q)]
        chosen = max(exact_matches, key=law_sort_key) if exact_matches else (items[0] if items else None)
        if chosen is not None:
            mst = (chosen.findtext("법령일련번호") or "").strip()
            name = chosen.findtext("법령명한글", q)
            prev_mst, prev_eff = find_prev_law_mst(q, chosen, exact_matches, existing_history)
            log(
                f"[법령 선택] {q} | 후보 {len(items)}건(정확일치 {len(exact_matches)}건) "
                f"→ MST={mst}, 시행={chosen.findtext('시행일자', '')} | 직전본={prev_mst or '없음'}"
            )
            if mst:
                detail = fetch_law_detail(mst, name, cat, prev_mst, prev_eff)
                if detail:
                    results.append(detail)
                    law_ok_by_cat[cat] = law_ok_by_cat.get(cat, 0) + 1

    for cat, expected in law_expected_by_cat.items():
        if law_ok_by_cat.get(cat, 0) == expected:
            ok_categories.add(cat)

    admrul_specs = [
        (("화재안전성능기준", "NFPC"), "NFPC", ("화재안전성능기준", "nfpc")),
        (("화재안전기술기준", "NFTC"), "NFTC", ("화재안전기술기준", "nftc")),
    ]
    for queries, cat, title_kws in admrul_specs:
        cat_items, cat_ok, cat_err = fetch_admrul_category_all(
            queries, cat, title_kws, cached_by_id, existing_history
        )
        if cat_ok:
            results.extend(cat_items)
            ok_categories.add(cat)
        elif api_status == "OK":
            api_status = cat_err

    log(f"[법제처 소방 완료] {len(results)}건 ({time.monotonic() - t_all:.1f}s)")
    return results, api_status, ok_categories


def fetch_building_laws(
    existing_building: list[dict],
    existing_archive: list[dict],
) -> tuple[list[dict], set[str]]:
    """건축 방화·설비 규칙 별도 수집 (오류 시 기존 소방/예고 시트에 영향 없음)."""
    if not LAW_API_OC:
        return [], set()

    t0 = time.monotonic()
    existing_history = existing_building + existing_archive
    results: list[dict] = []
    ok_cats: set[str] = set()

    for q, cat in BUILDING_LAW_TARGETS:
        try:
            root, status = fetch_xml(BASE_SEARCH_URL, {
                "OC": LAW_API_OC,
                "target": "law",
                "type": "XML",
                "query": q,
                "display": 20,
                "sort": "efdes",
            })
            if root is None:
                log(f"[건축법령 검색 실패] {q}: {status}")
                continue

            items = root.findall("law")
            exact_matches = [it for it in items if norm_text(it.findtext("법령명한글")) == norm_text(q)]
            chosen = max(exact_matches, key=law_sort_key) if exact_matches else (items[0] if items else None)
            if chosen is None:
                continue

            mst = (chosen.findtext("법령일련번호") or "").strip()
            name = chosen.findtext("법령명한글", q)
            prev_mst, prev_eff = find_prev_law_mst(q, chosen, exact_matches, existing_history)
            log(
                f"[건축법령 선택] {q} | 후보 {len(items)}건(정확일치 {len(exact_matches)}건) "
                f"→ MST={mst}, 시행={chosen.findtext('시행일자', '')} | 직전본={prev_mst or '없음'}"
            )
            if mst:
                detail = fetch_law_detail(mst, name, cat, prev_mst, prev_eff)
                if detail:
                    results.append(detail)
                    ok_cats.add(cat)
        except Exception as e:
            log(f"[건축법령 수집 예외 — 건너뜀] {q}: {e}")

    log(f"[법제처 건축 완료] {len(results)}건 ({time.monotonic() - t0:.1f}s)")
    return results, ok_cats


def make_stable_draft_id(notice_type: str, title: str) -> str:
    digest = hashlib.md5(f"{notice_type}|{title}".encode("utf-8")).hexdigest()[:12]
    return f"op-{digest}"


def looks_like_ministry(text: str, title: str) -> bool:
    c = (text or "").strip()
    if not c or len(c) > 50 or c == title:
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
        rows = [r for r in tbl.select("tbody tr") if r.select_one("a")]
        if not rows:
            rows = [r for r in tbl.select("tr") if r.select_one("td") and r.select_one("a")]
        if len(rows) > best_count:
            best_count = len(rows)
            best_table = tbl
    return best_table


def detect_notice_status(period: str, status_cell: str, today_digits: str) -> str:
    sc = (status_cell or "").strip()
    if any(k in sc for k in ("마감", "종료", "완료")):
        return "예고종료"
    dates = re.findall(r"(20\d{2})\s*[.\-/]\s*(\d{1,2})\s*[.\-/]\s*(\d{1,2})", period or "")
    if len(dates) >= 2:
        end_digits = f"{dates[-1][0]}{int(dates[-1][1]):02d}{int(dates[-1][2]):02d}"
        if end_digits < today_digits:
            return "예고종료"
    return "의견수렴중"


def parse_notice_rows(
    soup: BeautifulSoup,
    page_url: str,
    notice_type: str,
    today_digits: str,
) -> tuple[list[dict], list[str]]:
    tbl = pick_notice_table(soup)
    if tbl is None:
        return [], []

    header_row = tbl.select_one("thead tr") or next((r for r in tbl.select("tr") if r.select("th")), None)
    headers = [th.get_text(" ", strip=True) for th in header_row.select("th")] if header_row else []
    col_map: dict[str, int] = {}
    for idx, h in enumerate(headers):
        hc = re.sub(r"\s+", "", h)
        if any(k in hc for k in ("소관", "부처", "기관", "발령")) and not any(b in hc for b in ("번호", "일", "기간")):
            col_map.setdefault("ministry", idx)
        elif any(k in hc for k in ("접수기간", "예고기간", "의견기간")):
            col_map.setdefault("period", idx)
        elif "기간" in hc and "남은" not in hc:
            col_map.setdefault("period", idx)
        elif any(k in hc for k in ("상태", "진행")):
            col_map.setdefault("status", idx)
        elif any(k in hc for k in ("법령명", "행정규칙", "제명", "제목", "안건", "예고명")):
            col_map.setdefault("title", idx)

    rows = tbl.select("tbody tr") or [r for r in tbl.select("tr") if r.select("td")]
    parsed = []
    for row in rows:
        link = row.select_one("a[href]") or row.select_one("a")
        cols = [c.get_text(" ", strip=True) for c in row.select("td")]
        if not link or not cols:
            continue
        title = link.get_text(" ", strip=True)
        if not title or any(x in title for x in ("등록된", "없습니다", "검색결과")):
            continue

        href = (link.get("href") or "").strip()
        if not href or href.lower().startswith("javascript:"):
            onclick = (link.get("onclick") or "")
            m_url = re.search(r"['\"](/gcom/[^'\"]+)['\"]", onclick)
            full_url = urljoin(page_url, m_url.group(1)) if m_url else page_url
        else:
            full_url = urljoin(page_url, href)

        ministry = "-"
        m_idx = col_map.get("ministry")
        if m_idx is not None and m_idx < len(cols):
            cand = cols[m_idx].strip()
            if cand and (not title or title[:15] not in cand) and len(cand) <= 65:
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

        s_idx = col_map.get("status")
        status_cell = cols[s_idx] if (s_idx is not None and s_idx < len(cols)) else ""
        status_label = detect_notice_status(period, status_cell, today_digits)
        row_text = " ".join(cols)

        parsed.append({
            "id": make_stable_draft_id(notice_type, title),
            "type": notice_type,
            "title": title,
            "ministry": ministry,
            "period": period,
            "status": status_label,
            "summary": "국민참여입법센터에 등록된 소방 관련 예고안입니다. 미확정 단계이므로 원문 및 의견수렴 결과를 참고용으로 확인하세요.",
            "attachments": [],
            "sourceUrl": full_url,
            "filterVer": FILTER_VER,
            "_rowText": row_text,
        })
    return parsed, headers


def summarize_forms(soup: BeautifulSoup) -> tuple[list[str], list[str]]:
    raw_inputs = []
    raw_selects = []
    for form in soup.find_all("form"):
        for inp in form.find_all("input"):
            inp_type = (inp.get("type") or "text").lower()
            inp_name = (inp.get("name") or "").strip()
            if inp_type in ("text", "search") and inp_name:
                raw_inputs.append(inp_name)
        for sel in form.find_all("select"):
            s_name = (sel.get("name") or "").strip()
            if s_name:
                opts = [
                    f"{o.get('value', '')}={o.get_text(strip=True)[:10]}"
                    for o in sel.find_all("option")[:8]
                ]
                raw_selects.append(f"{s_name}({','.join(opts)})")
    return sorted(set(raw_inputs)), raw_selects


def find_select_option_value(soup: BeautifulSoup, select_name: str, target_text: str) -> str:
    sel = soup.find("select", attrs={"name": select_name})
    if not sel:
        return ""
    exact = ""
    partial = ""
    for opt in sel.find_all("option"):
        val = (opt.get("value") or "").strip()
        txt = opt.get_text(" ", strip=True)
        if not val:
            continue
        if txt == target_text:
            exact = val
            break
        if target_text in txt and not partial:
            partial = val
    return exact or partial


def detect_page_param(soup: BeautifulSoup) -> str:
    for a in soup.select("a[href]"):
        m = re.search(r"[?&](pageIndex|pageNo|currentPage|pageNum|page)=\d+", a["href"])
        if m:
            return m.group(1)
    return "pageIndex"


def draft_sort_key(item: dict) -> tuple[str, int]:
    dates = re.findall(r"(20\d{2})\s*[.\-/]\s*(\d{1,2})\s*[.\-/]\s*(\d{1,2})", item.get("period", ""))
    start_d = f"{dates[0][0]}{int(dates[0][1]):02d}{int(dates[0][2]):02d}" if dates else "00000000"
    m = re.search(r"/(\d+)(?:\?|$)", item.get("sourceUrl", ""))
    num = int(m.group(1)) if m else 0
    return (start_d, num)


def extract_link_url(tag, base_url: str) -> str:
    href = (tag.get("href") or "").strip()
    if href and not href.startswith("#") and not href.lower().startswith("javascript:"):
        return urljoin(base_url, href)
    onclick = (tag.get("onclick") or "").strip()
    m = re.search(r"['\"]((?:https?://|/)[^'\"]+)['\"]", onclick)
    if m:
        return urljoin(base_url, m.group(1))
    return ""


def build_opinion_file_url(file_seq: str, file_key: str, scripts_text: str, page_url: str) -> str:
    m_fn = re.search(r"function\s+fnDownload\s*\([^)]*\)\s*\{([^}]{0,800})\}", scripts_text, flags=re.DOTALL)
    if m_fn:
        body = m_fn.group(1)
        m_path = re.search(r"['\"](/[^'\"?#]+)['\"]", body)
        if m_path:
            base_path = urljoin(page_url, m_path.group(1))
            if "fileKey" in body or "atchFile" in body or "fileSeq" in body:
                sep = "&" if "?" in base_path else "?"
                return f"{base_path}{sep}fileSeq={file_seq}&fileKey={file_key}"
            return f"{base_path}/{file_seq}/{file_key}"
    return urljoin(page_url, f"/file/download/{file_seq}/{file_key}")


def fetch_notice_detail(url: str) -> tuple[str, list[dict]]:
    if not url or "opinion.lawmaking.go.kr/gcom/" not in url:
        return "", []
    try:
        res = http_get(url, timeout=(6, 12), retries=0)
        soup = BeautifulSoup(res.text, "html.parser")
        scripts_text = "\n".join(s.get_text(" ", strip=False) for s in soup.find_all("script"))

        attachments: list[dict] = []
        seen_names: set[str] = set()
        file_ext_re = re.compile(r"\.(hwp|hwpx|pdf|doc|docx|xls|xlsx|zip)\b", re.IGNORECASE)

        for btn in soup.find_all(["button", "a"]):
            onclick = (btn.get("onclick") or "").strip()
            raw_name = btn.get_text(" ", strip=True)
            if not raw_name or len(raw_name) > 180:
                continue
            if any(skip in raw_name for skip in ("바로보기", "미리보기")):
                continue

            # 숨은 '다운로드' 텍스트만 제거하고 실제 파일명 유지
            name = re.sub(r"\s*다운로드\s*", " ", raw_name).strip()
            if not name:
                continue

            m_dl = re.search(r"fnDownload\s*\(\s*['\"]?(\d+)['\"]?\s*,\s*['\"]([^'\"]+)['\"]", onclick)
            if m_dl:
                if name in seen_names:
                    continue
                seen_names.add(name)
                f_seq, f_key = m_dl.group(1), m_dl.group(2)
                dl_url = build_opinion_file_url(f_seq, f_key, scripts_text, url)
                is_comp = ("대비표" in name) or ("신" in name and "구" in name and "조문" in name)
                attachments.append({
                    "name": name,
                    "downloadUrl": dl_url,
                    "viewUrl": "",
                    "isComparison": is_comp,
                })
                continue

            href = (btn.get("href") or "").strip()
            is_file = bool(file_ext_re.search(name)) or any(
                k in (href + " " + onclick).lower()
                for k in ("filedown", "download", "atchfile", "getfile", "file/down")
            )
            if not is_file or name in seen_names:
                continue
            seen_names.add(name)
            dl_url = extract_link_url(btn, url) or url
            is_comp = ("대비표" in name) or ("신" in name and "구" in name and "조문" in name)
            attachments.append({
                "name": name,
                "downloadUrl": dl_url,
                "viewUrl": "",
                "isComparison": is_comp,
            })

        attachments.sort(key=lambda x: (not x["isComparison"], x["name"]))
        attachments = attachments[:10]

        for tag in soup.select("script, style, nav, header, footer"):
            tag.decompose()
        text = soup.get_text("\n", strip=True)
        m = re.search(
            r"2\.\s*주요\s*내용\s*(.*?)(?=\n\s*3\.\s*의견\s*제출|\n\s*3\.\s*그\s*밖의|\Z)",
            text,
            flags=re.DOTALL,
        )
        if not m:
            m = re.search(
                r"1\.\s*(?:개정|제정)\s*이유\s*(.*?)(?=\n\s*2\.\s*주요\s*내용|\Z)",
                text,
                flags=re.DOTALL,
            )
        summary = clean_text(m.group(1))[:1000] if m else ""
        return summary, attachments
    except Exception:
        return "", []


def fetch_opinion_notices(now: datetime) -> tuple[list[dict], set[str]]:
    t_all = time.monotonic()
    today_digits = now.strftime("%Y%m%d")
    st_yd = (now - timedelta(days=ADMPP_LOOKBACK_DAYS)).strftime("%Y%m%d")
    ed_yd = today_digits

    notices: list[dict] = []
    seen_ids: set[str] = set()
    seen_url_keys: set[str] = set()
    ok_types: set[str] = set()

    def add_if_fire(rows: list[dict], agency_hint: str = "") -> int:
        added = 0
        for row in rows:
            row_text = row.pop("_rowText", "")
            keep = is_fire_notice(row["title"], row["ministry"]) or (
                bool(agency_hint) and agency_hint in row_text
            )
            if not keep:
                continue
            if row["ministry"] == "-" and agency_hint:
                row["ministry"] = agency_hint
            url_key = extract_notice_url_key(row.get("sourceUrl", ""))
            if row["id"] in seen_ids or (url_key and url_key in seen_url_keys):
                continue
            seen_ids.add(row["id"])
            if url_key:
                seen_url_keys.add(url_key)
            notices.append(row)
            added += 1
        return added

    og_url = "https://opinion.lawmaking.go.kr/gcom/ogLmPp"
    try:
        t0 = time.monotonic()
        res = http_get(og_url, timeout=(6, 15), retries=0)
        ok_types.add("입법예고")
        soup = BeautifulSoup(res.text, "html.parser")
        base_rows, headers = parse_notice_rows(soup, og_url, "입법예고", today_digits)
        page_param = detect_page_param(soup)
        fire_org_code = find_select_option_value(soup, "cptOfiOrgCd", "소방청")
        matched_base = add_if_fire(base_rows)
        log(
            f"[입법센터 기본] 입법예고 | 헤더: {headers} | 원본: {len(base_rows)}건 "
            f"| 필터통과: {matched_base}건 | 소방청코드: {fire_org_code or '미감지'} ({time.monotonic() - t0:.1f}s)"
        )

        if len(base_rows) >= 20:
            try:
                t_p2 = time.monotonic()
                p2 = http_get(og_url, params={page_param: 2}, timeout=(6, 15), retries=0)
                p2_rows, _ = parse_notice_rows(BeautifulSoup(p2.text, "html.parser"), og_url, "입법예고", today_digits)
                add_if_fire(p2_rows)
                log(f"[입법센터 2p] 입법예고 | 원본: {len(p2_rows)}건 ({time.monotonic() - t_p2:.1f}s)")
            except Exception as pe:
                log(f"[입법센터 입법예고 2p 건너뜀] {pe}")

        og_queries: list[tuple[str, dict, str]] = []
        if fire_org_code:
            og_queries.append((f"cptOfiOrgCd={fire_org_code}(소방청)", {"cptOfiOrgCd": fire_org_code}, "소방청"))
        for kw in ("소방", "화재", "위험물", "다중이용업소"):
            og_queries.append((f"lsNm={kw}", {"lsNm": kw}, ""))

        for label, q_params, agency_hint in og_queries:
            t_q = time.monotonic()
            seen_q: set[str] = set()
            q_raw = 0
            q_added = 0
            q_first = "-"
            for pg in range(1, 3):
                req_params = dict(q_params)
                if pg > 1:
                    req_params[page_param] = pg
                try:
                    sr = http_get(og_url, params=req_params, timeout=(6, 15), retries=0)
                    s_rows, _ = parse_notice_rows(BeautifulSoup(sr.text, "html.parser"), og_url, "입법예고", today_digits)
                    if pg == 1 and s_rows:
                        q_first = f"{s_rows[0]['title'][:30]} ({s_rows[0]['ministry']})"
                    new_t = {r["title"] for r in s_rows} - seen_q
                    if not new_t:
                        break
                    seen_q.update(new_t)
                    q_raw += len(s_rows)
                    q_added += add_if_fire(s_rows, agency_hint=agency_hint)
                    if len(s_rows) < 20:
                        break
                except Exception as se:
                    log(f"[입법센터 검색 실패] 입법예고 ({label}, p{pg}) ({time.monotonic() - t_q:.1f}s): {se}")
                    break
            log(f"[입법센터 검색] 입법예고 | {label} | 원본: {q_raw}건 | 신규추가: {q_added}건 ({time.monotonic() - t_q:.1f}s) | 첫행: {q_first}")
    except Exception as e:
        log(f"[입법센터 입법예고 수집 실패] {e}")

    adm_url = "https://opinion.lawmaking.go.kr/gcom/admpp"
    adm_base_params = {
        "myOpnYn": "",
        "lsClsCd": "",
        "closing": "",
        "pntcNo": "",
        "pntcNo2": "",
        "stYd": st_yd,
        "edYd": ed_yd,
    }
    try:
        t0 = time.monotonic()
        res = http_get(
            adm_url,
            params={**adm_base_params, "asndOfiNm": "", "admRulNm": ""},
            timeout=(6, 15),
            retries=0,
        )
        ok_types.add("행정예고")
        soup = BeautifulSoup(res.text, "html.parser")
        base_rows, headers = parse_notice_rows(soup, adm_url, "행정예고", today_digits)
        raw_inputs, raw_selects = summarize_forms(soup)
        page_param = detect_page_param(soup)
        matched_base = add_if_fire(base_rows)
        first_txt = f"{base_rows[0]['title'][:30]} ({base_rows[0]['ministry']})" if base_rows else "-"
        log(
            f"[입법센터 기본] 행정예고(admpp) | 기간: {st_yd}~{ed_yd} | 헤더: {headers} | 원본: {len(base_rows)}건 "
            f"| 필터통과: {matched_base}건 ({time.monotonic() - t0:.1f}s) | 폼입력: {raw_inputs} | 셀렉트: {raw_selects[:3]} | 첫행: {first_txt}"
        )

        adm_queries: list[tuple[str, dict, str]] = [
            ("asndOfiNm=국립소방연구원", {"asndOfiNm": "국립소방연구원", "admRulNm": ""}, "국립소방연구원"),
            ("asndOfiNm=소방청", {"asndOfiNm": "소방청", "admRulNm": ""}, "소방청"),
            ("admRulNm=소방", {"asndOfiNm": "", "admRulNm": "소방"}, ""),
            ("admRulNm=화재", {"asndOfiNm": "", "admRulNm": "화재"}, ""),
            ("admRulNm=무선통신보조", {"asndOfiNm": "", "admRulNm": "무선통신보조"}, ""),
            ("admRulNm=위험물", {"asndOfiNm": "", "admRulNm": "위험물"}, ""),
        ]
        for label, q_extra, agency_hint in adm_queries:
            t_q = time.monotonic()
            seen_q = set()
            q_raw = 0
            q_added = 0
            q_first = "-"
            for pg in range(1, 4):
                req_params = {**adm_base_params, **q_extra}
                if pg > 1:
                    req_params[page_param] = pg
                try:
                    sr = http_get(adm_url, params=req_params, timeout=(6, 15), retries=0)
                    s_rows, _ = parse_notice_rows(BeautifulSoup(sr.text, "html.parser"), adm_url, "행정예고", today_digits)
                    if pg == 1 and s_rows:
                        q_first = f"{s_rows[0]['title'][:30]} ({s_rows[0]['ministry']})"
                    new_keys = {extract_notice_url_key(r["sourceUrl"]) or r["title"] for r in s_rows} - seen_q
                    if not new_keys:
                        break
                    seen_q.update(new_keys)
                    q_raw += len(s_rows)
                    q_added += add_if_fire(s_rows, agency_hint=agency_hint)
                    if len(s_rows) < 10:
                        break
                except Exception as se:
                    log(f"[입법센터 검색 실패] 행정예고 ({label}, p{pg}) ({time.monotonic() - t_q:.1f}s): {se}")
                    break
            log(f"[입법센터 검색] 행정예고 | {label} | 원본: {q_raw}건 | 신규추가: {q_added}건 ({time.monotonic() - t_q:.1f}s) | 첫행: {q_first}")
    except Exception as e:
        log(f"[입법센터 행정예고 수집 실패] {e}")

    notices.sort(key=draft_sort_key, reverse=True)
    target_notices = notices[:150]
    if target_notices:
        with ThreadPoolExecutor(max_workers=4) as ex:
            fut_map = {ex.submit(fetch_notice_detail, it["sourceUrl"]): it for it in target_notices}
            filled = 0
            att_cnt = 0
            for fut in as_completed(fut_map):
                summary_txt, atts = fut.result()
                if summary_txt:
                    fut_map[fut]["summary"] = summary_txt
                    filled += 1
                if atts:
                    fut_map[fut]["attachments"] = atts
                    att_cnt += 1
        log(f"[입법센터 상세 추출] 주요내용 {filled}/{len(target_notices)}건 | 첨부파일 {att_cnt}/{len(target_notices)}건")

    log(f"[입법센터 전체 완료] {len(target_notices)}건 ({time.monotonic() - t_all:.1f}s)")
    return target_notices, ok_types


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
        log(f"[기존 data.json 로드 실패 — 새로 생성] {e}")
        return {}


def merge_with_archive(
    existing: dict,
    new_confirmed: list[dict],
    ok_categories: set[str],
    new_building: list[dict],
    ok_building_cats: set[str],
    new_drafts: list[dict],
    ok_draft_types: set[str],
    today_str: str,
) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    prev_confirmed = existing.get("confirmedLaws") or []
    prev_building = existing.get("buildingLaws") or []
    prev_drafts = existing.get("draftNotices") or []
    prev_archive = existing.get("archivedItems") or []

    final_confirmed = list(new_confirmed)
    if new_confirmed:
        new_confirmed_ids = {item["id"] for item in new_confirmed}
        new_confirmed_titles = {norm_text(item.get("title")) for item in new_confirmed}
        for old_item in prev_confirmed:
            if (
                old_item.get("category") not in ok_categories
                and old_item.get("id") not in new_confirmed_ids
                and norm_text(old_item.get("title")) not in new_confirmed_titles
            ):
                final_confirmed.append(old_item)
    else:
        final_confirmed = list(prev_confirmed)

    final_building = list(new_building)
    if new_building:
        new_bldg_ids = {item["id"] for item in new_building}
        new_bldg_titles = {norm_text(item.get("title")) for item in new_building}
        for old_item in prev_building:
            if (
                old_item.get("category") not in ok_building_cats
                and old_item.get("id") not in new_bldg_ids
                and norm_text(old_item.get("title")) not in new_bldg_titles
            ):
                final_building.append(old_item)
    else:
        final_building = list(prev_building)

    final_drafts = list(new_drafts)
    for old_item in prev_drafts:
        if old_item.get("type") not in ok_draft_types and is_keepable_draft(old_item):
            final_drafts.append(old_item)
    final_drafts.sort(key=draft_sort_key, reverse=True)

    prev_seen_map = {
        item.get("id"): item.get("firstSeenAt")
        for item in (prev_confirmed + prev_building + prev_drafts + prev_archive)
        if item.get("id") and item.get("firstSeenAt")
    }
    for item in final_confirmed + final_building + final_drafts:
        item["firstSeenAt"] = prev_seen_map.get(item["id"], today_str)

    current_confirmed_ids = {item["id"] for item in final_confirmed}
    current_building_ids = {item["id"] for item in final_building}
    current_draft_ids = {item["id"] for item in final_drafts}
    current_draft_titles = {item["title"] for item in final_drafts}

    newly_archived = []

    if new_confirmed:
        for old_item in prev_confirmed:
            if old_item.get("category") not in ok_categories:
                continue
            if old_item.get("id") not in current_confirmed_ids:
                archived = dict(old_item)
                archived["originSheet"] = "법제처 확정"
                archived["archivedAt"] = today_str
                archived["archiveReason"] = "새 개정본 반영 또는 최신 목록 갱신으로 이동"
                newly_archived.append(archived)

    if new_building:
        for old_item in prev_building:
            if old_item.get("category") not in ok_building_cats:
                continue
            if old_item.get("id") not in current_building_ids:
                archived = dict(old_item)
                archived["originSheet"] = "건축 방화·설비"
                archived["archivedAt"] = today_str
                archived["archiveReason"] = "새 개정본 반영으로 이동"
                newly_archived.append(archived)

    if ok_draft_types:
        for old_item in prev_drafts:
            if old_item.get("type") not in ok_draft_types:
                continue
            if not is_keepable_draft(old_item):
                continue
            old_id = old_item.get("id", "")
            old_title = old_item.get("title", "")
            if old_id in current_draft_ids or old_title in current_draft_titles:
                continue
            archived = dict(old_item)
            archived["originSheet"] = "입법센터 예고"
            archived["archivedAt"] = today_str
            archived["archiveReason"] = "예고 기간 종료(조회 범위 초과) 또는 목록에서 내려가 이동"
            archived["status"] = "목록 종료(아카이브)"
            newly_archived.append(archived)

    merged_archive = []
    seen_archive_keys = set()
    for item in newly_archived + prev_archive:
        origin = item.get("originSheet", "법제처 확정")
        item_id = item.get("id", "")
        item_title = item.get("title", "")
        if origin == "법제처 확정" and item_id in current_confirmed_ids:
            continue
        if origin == "건축 방화·설비" and item_id in current_building_ids:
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
    return final_confirmed, final_building, final_drafts, merged_archive[:MAX_ARCHIVE_ITEMS]


def backfill_archived_attachments(archived_items: list[dict], max_items: int = 20) -> None:
    targets = [
        it for it in archived_items
        if it.get("originSheet") == "입법센터 예고"
        and not it.get("attachments")
        and "opinion.lawmaking.go.kr/gcom/" in (it.get("sourceUrl") or "")
    ][:max_items]
    if not targets:
        return
    filled = 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        fut_map = {ex.submit(fetch_notice_detail, it["sourceUrl"]): it for it in targets}
        for fut in as_completed(fut_map):
            summary_txt, atts = fut.result()
            it = fut_map[fut]
            if atts:
                it["attachments"] = atts
                filled += 1
            if summary_txt and (not it.get("summary") or "미확정 단계이므로" in it.get("summary", "")):
                it["summary"] = summary_txt
    log(f"[아카이브 첨부파일 보완] 대상 {len(targets)}건 중 {filled}건 채움")


def main():
    t_start = time.monotonic()
    now = now_kst()
    today_str = now.strftime("%Y.%m.%d")
    attempt_at_str = now.strftime("%Y.%m.%d %H:%M KST")
    log("fetch_laws.py v2.6 시작")
    existing = load_existing_data()

    new_confirmed, api_status, ok_categories = fetch_confirmed_laws(
        existing.get("confirmedLaws") or [],
        existing.get("archivedItems") or [],
    )

    try:
        new_building, ok_building_cats = fetch_building_laws(
            existing.get("buildingLaws") or [],
            existing.get("archivedItems") or [],
        )
    except Exception as e:
        log(f"[건축법령 전체 예외 — 기존 유지] {e}")
        new_building, ok_building_cats = [], set()

    new_drafts, ok_draft_types = fetch_opinion_notices(now)

    final_confirmed, final_building, final_drafts, archived_items = merge_with_archive(
        existing,
        new_confirmed,
        ok_categories,
        new_building,
        ok_building_cats,
        new_drafts,
        ok_draft_types,
        today_str,
    )

    backfill_archived_attachments(archived_items)

    has_fresh_data = bool(new_confirmed) or bool(new_building) or bool(ok_draft_types)
    display_updated_at = (
        attempt_at_str
        if has_fresh_data
        else (existing.get("updatedAt") or attempt_at_str)
    )

    payload = {
        "updatedAt": display_updated_at,
        "lastAttemptAt": attempt_at_str,
        "apiStatus": api_status if new_confirmed else f"기존 데이터 유지 ({api_status})",
        "confirmedLaws": final_confirmed,
        "buildingLaws": final_building,
        "draftNotices": final_drafts,
        "archivedItems": archived_items,
    }
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    log(
        f"완료 | 총 {time.monotonic() - t_start:.1f}s | 기준시각: {display_updated_at} | 시도시각: {attempt_at_str} | "
        f"상태: {payload['apiStatus']} | 소방확정: {len(final_confirmed)}건 | 건축규칙: {len(final_building)}건 | 예고: {len(final_drafts)}건 | 누적 아카이브: {len(archived_items)}건"
    )


if __name__ == "__main__":
    main()
