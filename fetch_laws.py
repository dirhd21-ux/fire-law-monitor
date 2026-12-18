import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

import requests
from bs4 import BeautifulSoup

LAW_API_OC = os.environ.get("LAW_API_OC", "").strip()

BASE_SEARCH_URL = "https://www.law.go.kr/DRF/lawSearch.do"
BASE_SERVICE_URL = "https://www.law.go.kr/DRF/lawService.do"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; FireLawMonitor/1.1)"}
KST = timezone(timedelta(hours=9))
DATA_FILE = "data.json"
MAX_ARCHIVE_ITEMS = 500


def now_kst() -> datetime:
    return datetime.now(KST)


def format_date(yyyymmdd: str) -> str:
    digits = re.sub(r"\D", "", yyyymmdd or "")
    if len(digits) == 8:
        return f"{digits[:4]}.{digits[4:6]}.{digits[6:8]}"
    return yyyymmdd.strip() if yyyymmdd else "-"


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
    return re.sub(r"\s+\n", "\n", "".join(elem.itertext())).strip()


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
    if any(k in text for k in ["소화기", "스프링클러", "옥내소화전", "옥외소화전", "물분무", "포소화", "이산화탄소", "할론", "청정소화"]):
        return "소화설비"
    if any(k in text for k in ["감지기", "자동화재탐지", "경보", "비상방송", "시각경보", "속보", "누전경보", "가스누설"]):
        return "경보설비"
    if any(k in text for k in ["제연", "연결송수관", "연결살수", "비상콘센트", "무선통신보조", "소화용수", "피난", "유도등", "비상조명"]):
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
    prom_date = format_date(basic.findtext("공포일자", "") if basic is not None else "")
    eff_date = format_date(basic.findtext("시행일자", "") if basic is not None else "")
    rev_type = (basic.findtext("제개정구분") if basic is not None else "") or "개정"

    reason = get_full_text(body_root.find(".//개정이유내용"))
    if not reason:
        reason = f"{law_name} ({rev_type}) — 상세 개정이유는 국가법령정보센터 원문에서 확인하세요."

    addendums = body_root.findall(".//부칙단위")
    latest_addendum = ""
    if addendums:
        latest_addendum = "\n".join(
            get_full_text(p) for p in addendums[-1].findall(".//부칙내용") if get_full_text(p)
        )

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
            first_line = (new_txt or old_txt).splitlines()[0][:40]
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
            get_full_text(el) for el in body_root.findall(".//부칙내용") if get_full_text(el)
        )
        rev_reason = get_full_text(body_root.find(".//제개정이유내용"))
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
            "display": 5,
            "sort": "efdes",
        })
        if root is None:
            api_status = status
            continue

        items = root.findall("law")
        chosen = next((it for it in items if (it.findtext("법령명한글") or "").strip() == q), items[0] if items else None)
        if chosen is not None:
            mst = chosen.findtext("법령일련번호")
            name = chosen.findtext("법령명한글", q)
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


def fetch_opinion_notices() -> tuple[list[dict], bool]:
    """시트 2: 국민참여입법센터 입법·행정예고 참고용 수집"""
    notices = []
    seen_ids = set()
    any_success = False
    urls = [
        ("입법예고", "https://opinion.lawmaking.go.kr/gcom/ogLmPp"),
        ("행정예고", "https://opinion.lawmaking.go.kr/gcom/admPp"),
    ]
    for notice_type, url in urls:
        try:
            res = requests.get(url, params={"searchWord": "소방"}, headers=HEADERS, timeout=15)
            res.raise_for_status()
            any_success = True
            soup = BeautifulSoup(res.text, "html.parser")
            for row in soup.select("table tbody tr")[:10]:
                link = row.select_one("a[href]")
                cols = [c.get_text(" ", strip=True) for c in row.select("td")]
                if not link or len(cols) < 3:
                    continue
                title = link.get_text(" ", strip=True)
                if not title or "등록된" in title:
                    continue
                item_id = make_stable_draft_id(notice_type, title)
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                href = link["href"]
                full_url = href if href.startswith("http") else f"https://opinion.lawmaking.go.kr{href}"
                period = next((c for c in cols if "~" in c or "202" in c), "-")
                ministry = next((c for c in cols if any(m in c for m in ["소방청", "행정안전부", "국토", "부", "청"])), "소방청")
                notices.append({
                    "id": item_id,
                    "type": notice_type,
                    "title": title,
                    "ministry": ministry,
                    "period": period,
                    "status": "의견수렴중",
                    "summary": "국민참여입법센터에 등록된 예고안입니다. 미확정 단계이므로 원문 및 의견수렴 결과를 참고용으로 확인하세요.",
                    "sourceUrl": full_url,
                })
        except Exception as e:
            print(f"[입법센터 {notice_type} 수집 참고] {e}")
    return notices, any_success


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

    # 일시적 API/크롤링 장애로 0건이 반환되면 기존 목록을 보호 (오아카이브 방지)
    final_confirmed = new_confirmed if new_confirmed else prev_confirmed
    final_drafts = new_drafts if draft_ok else prev_drafts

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

    # 2) 시트 2(입법센터 예고)에서 기간 종료·목록 밀림으로 내려간 항목 이동
    if draft_ok:
        for old_item in prev_drafts:
            old_id = old_item.get("id", "")
            old_title = old_item.get("title", "")
            # 기존 순번형 ID(op-1 등)에서 해시형 ID로 업그레이드할 때 중복 아카이브 방지
            if old_id in current_draft_ids or old_title in current_draft_titles:
                continue
            archived = dict(old_item)
            archived["originSheet"] = "입법센터 예고"
            archived["archivedAt"] = today_str
            archived["archiveReason"] = "예고 기간 종료 또는 최신 목록에서 밀려 이동"
            archived["status"] = "목록 종료(아카이브)"
            newly_archived.append(archived)

    # 아카이브 중복 제거 및 최신 이동 항목 상단 유지 (현재 시트 1·2에 다시 뜬 항목은 제외)
    merged_archive = []
    seen_archive_keys = set()
    for item in newly_archived + prev_archive:
        origin = item.get("originSheet", "법제처 확정")
        item_id = item.get("id", "")
        item_title = item.get("title", "")
        if origin == "법제처 확정" and item_id in current_confirmed_ids:
            continue
        if origin == "입법센터 예고" and (item_id in current_draft_ids or item_title in current_draft_titles):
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
