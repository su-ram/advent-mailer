#!/usr/bin/env python3
"""
12월 모바일 배경화면 데일리 메일 발송기

images/MM-DD.(jpg|png|webp) 중 오늘(KST) 날짜에 해당하는 이미지를
구독자 전원에게 보낸다. 본문에는 미리보기, 첨부파일에는 원본 화질.

사용법
  python send_daily.py --check                  # 12/1~12/31 이미지 점검
  python send_daily.py --dry-run                # 오늘 보낼 내용/대상만 출력
  python send_daily.py --to me@example.com      # 나에게만 테스트 발송
  python send_daily.py --date 2026-12-05 --to me@example.com
  python send_daily.py                          # 실제 발송 (GitHub Actions가 매일 실행)
"""
from __future__ import annotations

import argparse
import csv
import html
import io
import json
import os
import smtplib
import ssl
import sys
import time
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent
IMAGES_DIR = ROOT / "images"
SENT_DIR = ROOT / "sent_log"
KST = ZoneInfo("Asia/Seoul")
IMAGE_EXTS = {".jpg": ("image", "jpeg"), ".jpeg": ("image", "jpeg"),
              ".png": ("image", "png"), ".webp": ("image", "webp")}

START_DATE = date.fromisoformat(os.getenv("START_DATE", "2026-12-01"))
END_DATE = date.fromisoformat(os.getenv("END_DATE", "2026-12-31"))
SERVICE_NAME = os.getenv("SERVICE_NAME", "12월의 배경화면")


# ---------------------------------------------------------------- 이미지
def find_image(d: date) -> Path | None:
    """images/12-01.jpg, 12-01.PNG 등 확장자 대소문자 무관하게 찾는다."""
    stem = f"{d:%m-%d}"
    if not IMAGES_DIR.exists():
        return None
    for p in sorted(IMAGES_DIR.iterdir()):
        if p.stem == stem and p.suffix.lower() in IMAGE_EXTS:
            return p
    return None


def load_captions() -> dict[str, dict]:
    """captions.csv (선택): date,title,message  — date는 12-01 형식"""
    path = ROOT / "captions.csv"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        return {row["date"].strip(): row for row in csv.DictReader(f) if row.get("date")}


def make_preview(path: Path) -> bytes:
    """메일 본문용 미리보기 (가볍게). 원본은 첨부로 따로 보낸다."""
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((720, 1600))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=82, optimize=True)
        return buf.getvalue()


# ---------------------------------------------------------------- 구독자
def _emails_from_rows(rows: list[list[str]]) -> list[str]:
    """첫 행에서 '이메일'/'email' 컬럼을 찾아 주소 목록을 뽑는다 (구글폼 응답 시트 그대로 사용 가능)."""
    if not rows:
        return []
    header = [h.strip().lower() for h in rows[0]]
    col = next((i for i, h in enumerate(header) if "email" in h or "이메일" in h or "메일" in h), None)
    if col is None:
        raise SystemExit(f"이메일 컬럼을 찾지 못했습니다. 헤더: {rows[0]}")
    out = []
    for r in rows[1:]:
        if col < len(r):
            e = r[col].strip().lower()
            if "@" in e and "." in e.split("@")[-1]:
                out.append(e)
    return out


def _read_csv(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def load_subscribers() -> list[str]:
    sheet_id = os.getenv("SHEET_ID")
    if sheet_id:
        import gspread  # 구글 시트 사용할 때만 필요

        creds = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
        sh = gspread.service_account_from_dict(creds).open_by_key(sheet_id)
        subs = _emails_from_rows(sh.worksheet(os.getenv("SUBSCRIBE_TAB", "구독")).get_all_values())
        unsub_tab = os.getenv("UNSUBSCRIBE_TAB", "수신거부")
        try:
            unsubs = _emails_from_rows(sh.worksheet(unsub_tab).get_all_values())
        except gspread.WorksheetNotFound:
            unsubs = []
    else:
        subs = _emails_from_rows(_read_csv(ROOT / "subscribers.csv"))
        unsubs = _emails_from_rows(_read_csv(ROOT / "unsubscribed.csv"))

    blocked = set(unsubs)
    seen, result = set(), []
    for e in subs:  # 가입 순서 유지 + 중복 제거
        if e not in seen and e not in blocked:
            seen.add(e)
            result.append(e)
    return result


# ---------------------------------------------------------------- 메일
def build_message(d: date, img: Path, preview: bytes, to: str, caption: dict) -> EmailMessage:
    day_no = (d - START_DATE).days + 1
    title = (caption.get("title") or "").strip() or f"{d.month}월 {d.day}일의 배경화면"
    note = (caption.get("message") or "").strip()
    unsub_url = os.getenv("UNSUBSCRIBE_URL", "")
    sender_name = os.getenv("FROM_NAME", SERVICE_NAME)
    sender = os.environ["FROM_EMAIL"]

    msg = EmailMessage()
    msg["Subject"] = f"[{SERVICE_NAME}] Day {day_no} · {title}"
    msg["From"] = formataddr((sender_name, sender))
    msg["To"] = to
    if unsub_url:
        msg["List-Unsubscribe"] = f"<{unsub_url}>"

    text = (f"{title}\n\n{note}\n\n"
            "첨부된 이미지를 저장해서 배경화면으로 설정하세요.\n"
            + (f"\n수신거부: {unsub_url}\n" if unsub_url else ""))
    msg.set_content(text)

    cid = make_msgid(domain="wallpaper.local")
    note_html = f'<p style="margin:0 0 16px;color:#555;line-height:1.6">{html.escape(note)}</p>' if note else ""
    unsub_html = (f'<a href="{html.escape(unsub_url)}" style="color:#999">수신거부</a>' if unsub_url else "")
    body = f"""<!doctype html><html><body style="margin:0;background:#f4f4f4">
<div style="max-width:420px;margin:0 auto;padding:24px 16px;font-family:-apple-system,'Apple SD Gothic Neo','Malgun Gothic',sans-serif;text-align:center">
  <p style="margin:0 0 4px;font-size:12px;letter-spacing:2px;color:#999">DAY {day_no} / {(END_DATE - START_DATE).days + 1}</p>
  <h1 style="margin:0 0 16px;font-size:20px;color:#222">{html.escape(title)}</h1>
  {note_html}
  <img src="cid:{cid[1:-1]}" alt="{html.escape(title)}" style="width:100%;max-width:360px;border-radius:16px;display:block;margin:0 auto">
  <p style="margin:20px 0 0;font-size:13px;color:#666;line-height:1.6">
    원본 화질은 <b>첨부파일</b>을 눌러 저장하세요.<br>저장 후 사진 앱에서 배경화면으로 설정하면 끝!
  </p>
  <p style="margin:32px 0 0;font-size:11px;color:#aaa">{html.escape(SERVICE_NAME)} · {unsub_html}</p>
</div></body></html>"""
    msg.add_alternative(body, subtype="html")
    msg.get_payload()[1].add_related(preview, "image", "jpeg", cid=cid)

    maintype, subtype = IMAGE_EXTS[img.suffix.lower()]
    msg.add_attachment(img.read_bytes(), maintype=maintype, subtype=subtype,
                       filename=f"wallpaper_{d:%Y%m%d}{img.suffix.lower()}")
    return msg


class Mailer:
    """SMTP 연결을 재사용하고, 끊기면 한 번 재연결한다."""

    def __init__(self):
        self.host = os.getenv("SMTP_HOST", "smtp.gmail.com")
        self.port = int(os.getenv("SMTP_PORT", "465"))
        self.user = os.environ["SMTP_USER"]
        self.password = os.environ["SMTP_PASSWORD"]
        self.conn: smtplib.SMTP | None = None

    def connect(self):
        ctx = ssl.create_default_context()
        if self.port == 465:
            self.conn = smtplib.SMTP_SSL(self.host, self.port, context=ctx, timeout=60)
        else:
            self.conn = smtplib.SMTP(self.host, self.port, timeout=60)
            self.conn.starttls(context=ctx)
        self.conn.login(self.user, self.password)

    def send(self, msg: EmailMessage):
        if self.conn is None:
            self.connect()
        try:
            self.conn.send_message(msg)
        except (smtplib.SMTPServerDisconnected, ConnectionError):
            self.connect()
            self.conn.send_message(msg)

    def close(self):
        if self.conn:
            try:
                self.conn.quit()
            except Exception:
                pass


# ---------------------------------------------------------------- 실행
def check_all() -> int:
    """기간 내 모든 날짜의 이미지를 점검한다."""
    captions = load_captions()
    missing, warnings = [], []
    d = START_DATE
    while d <= END_DATE:
        img = find_image(d)
        if not img:
            missing.append(f"{d:%m-%d}")
        else:
            mb = img.stat().st_size / 1024 / 1024
            with Image.open(img) as im:
                w, h = ImageOps.exif_transpose(im).size
            flag = []
            if mb > 10:
                flag.append(f"용량 큼 {mb:.1f}MB (10MB 이하 권장)")
            if w > h:
                flag.append(f"가로 이미지 {w}x{h}")
            if h < 1600:
                flag.append(f"해상도 낮음 {w}x{h}")
            cap = captions.get(f"{d:%m-%d}", {}).get("title", "")
            print(f"  {d:%m-%d}  {img.name:<14} {w}x{h:<5} {mb:5.1f}MB  {cap}")
            if flag:
                warnings.append(f"{d:%m-%d}: " + ", ".join(flag))
        d += timedelta(days=1)
    print()
    for w in warnings:
        print("  ⚠", w)
    if missing:
        print(f"  ✗ 이미지 없음 ({len(missing)}개): {', '.join(missing)}")
        return 1
    print(f"  ✓ {START_DATE} ~ {END_DATE} 이미지 모두 준비됨")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=os.getenv("TARGET_DATE") or None, help="YYYY-MM-DD (기본: 오늘 KST)")
    ap.add_argument("--to", default=os.getenv("TEST_TO") or None, help="이 주소로만 테스트 발송 (로그 기록 안 함)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    if args.check:
        return check_all()

    d = date.fromisoformat(args.date) if args.date else datetime.now(KST).date()
    if not (START_DATE <= d <= END_DATE) and not args.to:
        print(f"{d}: 발송 기간({START_DATE}~{END_DATE})이 아니므로 건너뜀")
        return 0

    img = find_image(d)
    if not img:
        print(f"✗ {d:%m-%d} 이미지가 images/ 폴더에 없습니다.", file=sys.stderr)
        return 1

    caption = load_captions().get(f"{d:%m-%d}", {})
    preview = make_preview(img)

    if args.to:
        recipients, log_path = [args.to.strip()], None
    else:
        recipients = load_subscribers()
        SENT_DIR.mkdir(exist_ok=True)
        log_path = SENT_DIR / f"{d.isoformat()}.txt"
        already = set(log_path.read_text().split()) if log_path.exists() else set()
        if already:
            print(f"이미 보낸 {len(already)}명은 건너뜀 (재실행)")
        recipients = [e for e in recipients if e not in already]

    print(f"{d} | {img.name} | 대상 {len(recipients)}명")
    if len(recipients) > 450 and os.getenv("SMTP_HOST", "smtp.gmail.com") == "smtp.gmail.com":
        print("⚠ Gmail 일일 발송 한도(약 500건)에 가깝습니다. README의 '구독자가 많아지면' 참고.")
    if args.dry_run:
        for e in recipients[:20]:
            print("  -", e)
        if len(recipients) > 20:
            print(f"  ... 외 {len(recipients) - 20}명")
        out = ROOT / f"preview_{d:%m-%d}.eml"
        os.environ.setdefault("FROM_EMAIL", "preview@example.com")
        out.write_bytes(bytes(build_message(d, img, preview, "preview@example.com", caption)))
        print(f"미리보기 메일 저장: {out.name} (메일 앱으로 열어보세요)")
        return 0

    interval = float(os.getenv("SEND_INTERVAL", "1.0"))
    mailer, ok, failed = Mailer(), 0, []
    try:
        for i, to in enumerate(recipients, 1):
            try:
                mailer.send(build_message(d, img, preview, to, caption))
                ok += 1
                if log_path:
                    with log_path.open("a") as f:
                        f.write(to + "\n")
                print(f"  [{i}/{len(recipients)}] ✓ {to}")
            except smtplib.SMTPRecipientsRefused:
                failed.append(to)
                print(f"  [{i}/{len(recipients)}] ✗ {to} (주소 거부)")
            except smtplib.SMTPDataError as e:
                # 한도 초과 등 — 더 보내도 실패하므로 중단. 다음 실행 때 남은 사람부터 이어서 보냄.
                print(f"  ✗ SMTP 오류로 중단: {e}", file=sys.stderr)
                failed.extend(recipients[i - 1:])
                break
            time.sleep(interval)
    finally:
        mailer.close()

    print(f"\n완료: 성공 {ok}, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
