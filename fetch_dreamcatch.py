#!/usr/bin/env python3
"""
국립창원대학교 드림캐치(DREAMCATCH) '모집중' 비교과 프로그램 자동 수집기
"""

from __future__ import annotations

import argparse
import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from typing import Any

import requests
from bs4 import BeautifulSoup

KST = timezone(timedelta(hours=9))

BASE_URL = "https://dreamcatch.changwon.ac.kr"
LIST_URL = (
    f"{BASE_URL}/user/Ep/EpMng010L.do"
    "?CURRENT_MENU_CODE=MENU0016&TOP_MENU_CODE=MENU0002"
)
DETAIL_URL_TEMPLATE = (
    f"{BASE_URL}/user/Ep/EpMng010PD.do"
    "?CURRENT_MENU_CODE=MENU0016&TOP_MENU_CODE=MENU0002"
    "&PRM_SEQ={prm_seq}&PRM_STEP={prm_step}"
)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}

FN_DETAIL_PATTERN = re.compile(
    r"fnDetail\s*\(\s*['\"]?(\d+)['\"]?\s*,\s*['\"]?([^,'\")\s]*)['\"]?\s*,\s*['\"]?(\d+)['\"]?\s*\)"
)


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def extract_list_items(html: str, active_only: bool = True) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "lxml")
    items: list[dict[str, Any]] = []
    seen_seqs: set[str] = set()

    candidates = soup.find_all(
        lambda tag: (
            (tag.get("onclick") and "fnDetail" in tag.get("onclick", ""))
            or (tag.get("href") and "fnDetail" in tag.get("href", ""))
        )
    )

    for el in candidates:
        raw_call = el.get("onclick") or el.get("href") or ""
        m = FN_DETAIL_PATTERN.search(raw_call)
        if not m:
            continue

        prm_seq, prm_gb, prm_step = m.group(1), m.group(2), m.group(3)
        if prm_seq in seen_seqs:
            continue

        card = el.find_parent(["li", "tr", "div"])
        for _ in range(4):
            if card is None:
                break
            card_text = clean_text(card.get_text(" ", strip=True))
            if any(k in card_text for k in ("모집기간", "모집중", "모집완료", "모집마감")):
                break
            card = card.find_parent(["li", "tr", "div"])

        card_text = clean_text(card.get_text(" ", strip=True)) if card else ""
        is_active = "모집중" in card_text and "모집완료" not in card_text and "모집마감" not in card_text

        if active_only and not is_active:
            continue

        title = clean_text(el.get_text(" ", strip=True))
        if not title and card:
            title = card_text[:120]

        seen_seqs.add(prm_seq)
        items.append(
            {
                "prm_seq": prm_seq,
                "prm_gb": prm_gb,
                "prm_step": prm_step,
                "status": "모집중" if is_active else "기타",
                "title": title,
                "list_summary": card_text[:400],
                "url": DETAIL_URL_TEMPLATE.format(prm_seq=prm_seq, prm_step=prm_step),
            }
        )

    return items


def parse_detail_page(html: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "lxml")

    for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.decompose()

    container = (
        soup.select_one("#contents, #content, .sub_contents, .contents_wrap, .board_view")
        or soup.body
        or soup
    )

    metadata: dict[str, str] = {}
    for tr in container.select("table tr"):
        ths = tr.find_all("th")
        tds = tr.find_all("td")
        if len(ths) == len(tds) and ths:
            for th, td in zip(ths, tds):
                k = clean_text(th.get_text(" ", strip=True))
                v = clean_text(td.get_text(" ", strip=True))
                if k and v:
                    metadata[k] = v
        elif len(ths) == 1 and len(tds) >= 1:
            k = clean_text(ths[0].get_text(" ", strip=True))
            v = clean_text(" ".join(td.get_text(" ", strip=True) for td in tds))
            if k and v:
                metadata[k] = v

    for dl in container.select("dl"):
        for dt, dd in zip(dl.find_all("dt"), dl.find_all("dd")):
            k = clean_text(dt.get_text(" ", strip=True))
            v = clean_text(dd.get_text(" ", strip=True))
            if k and v and k not in metadata:
                metadata[k] = v

    attachments: list[str] = []
    for a in container.find_all("a"):
        txt = clean_text(a.get_text(" ", strip=True))
        href = a.get("href", "") or ""
        onclick = a.get("onclick", "") or ""
        if any(
            ext in txt.lower()
            for ext in (".pdf", ".hwp", ".hwpx", ".docx", ".xlsx", ".zip", ".png", ".jpg")
        ) or any(
            kw in (href + onclick).lower() for kw in ("download", "filedown", "atchfile")
        ):
            if txt and txt not in attachments:
                attachments.append(txt)

    lines = [
        clean_text(line)
        for line in container.get_text("\n").splitlines()
        if clean_text(line)
    ]
    body_text = "\n".join(lines)[:6000]

    return {
        "detail_url": url,
        "metadata": metadata,
        "attachments": attachments,
        "body_text": body_text,
    }


def collect_dreamcatch(max_pages: int = 3, delay_sec: float = 1.5, active_only: bool = True) -> dict[str, Any]:
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)

    collected_at = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    errors: list[str] = []
    discovered: list[dict[str, Any]] = []
    seen_seqs: set[str] = set()

    for page in range(1, max_pages + 1):
        page_url = LIST_URL if page == 1 else f"{LIST_URL}&pageIndex={page}"
        try:
            resp = session.get(page_url, timeout=20)
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or "utf-8"
            page_items = extract_list_items(resp.text, active_only=active_only)
            new_count = 0
            for item in page_items:
                if item["prm_seq"] not in seen_seqs:
                    seen_seqs.add(item["prm_seq"])
                    discovered.append(item)
                    new_count += 1
            if page > 1 and new_count == 0:
                break
            time.sleep(delay_sec)
        except Exception as exc:
            errors.append(f"목록 {page}페이지 조회 실패: {exc}")
            break

    programs: list[dict[str, Any]] = []
    for item in discovered:
        detail_url = item["url"]
        try:
            resp = session.get(detail_url, headers={"Referer": LIST_URL}, timeout=20)
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or "utf-8"
            detail = parse_detail_page(resp.text, detail_url)
            programs.append({**item, **detail})
        except Exception as exc:
            errors.append(f"상세 조회 실패 (PRM_SEQ={item['prm_seq']}): {exc}")
            programs.append({**item, "detail_error": str(exc)})
        time.sleep(delay_sec)

    return {
        "collected_at": collected_at,
        "source_list_url": LIST_URL,
        "active_only": active_only,
        "total_programs": len(programs),
        "errors": errors,
        "programs": programs,
    }


def send_gmail(payload: dict[str, Any], gmail_user: str, app_password: str, to_addr: str) -> None:
    today_str = datetime.now(KST).strftime("%Y-%m-%d")
    subject = f"[드림캐치주간원시] {today_str} ({payload['total_programs']}건)"
    body = json.dumps(payload, ensure_ascii=False, indent=2)

    msg = MIMEText(body, _subtype="plain", _charset="utf-8")
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = to_addr

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
        smtp.login(gmail_user, app_password)
        smtp.sendmail(gmail_user, [to_addr], msg.as_string())


def main() -> int:
    parser = argparse.ArgumentParser(description="국립창원대 드림캐치 모집중 프로그램 수집기")
    parser.add_argument("--max-pages", type=int, default=3)
    parser.add_argument("--delay", type=float, default=1.5)
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--output", type=str, default="dreamcatch_raw.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    payload = collect_dreamcatch(
        max_pages=args.max_pages,
        delay_sec=args.delay,
        active_only=not args.all,
    )

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(
        f"[완료] 수집 시각: {payload['collected_at']} | "
        f"수집 건수: {payload['total_programs']} | 오류: {len(payload['errors'])}"
    )
    for err in payload["errors"]:
        print(f"  - ERROR: {err}", file=sys.stderr)

    if args.dry_run:
        return 0

    gmail_user = os.environ.get("GMAIL_USER", "").strip()
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    to_addr = os.environ.get("GMAIL_TO", gmail_user).strip()

    if not gmail_user or not app_password:
        print("[오류] GMAIL_USER 또는 GMAIL_APP_PASSWORD가 설정되지 않았습니다.", file=sys.stderr)
        return 1

    send_gmail(payload, gmail_user, app_password, to_addr)
    print(f"[발송 완료] {to_addr} 로 [드림캐치주간원시] 메일을 전송했습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
