#!/usr/bin/env python3
"""
12월 모바일 배경화면 데일리 메일 발송기

images/MM-DD/ 폴더 안의 이미지(jpg|png|webp, 여러 장 가능)를 오늘(KST) 날짜에 맞춰
구독자 전원에게 보낸다. 본문에는 미리보기, 첨부파일에는 원본 화질.
폴더 안 파일은 파일명 순서대로 보낸다 (01.jpg, 02.jpg ... 처럼 이름 붙이면 순서 지정 가능).
하루치 원본 합계는 20MB 이하로 (Gmail 메일 1통 한도 25MB).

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
import re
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
MAX_DAY_MB = 20


def find_images(d: date) -> list[Path]:
    """images/12-01/ 폴더 안 이미지를 파일명 순으로. (images/12-01.jpg 단일 파일도 호환)"""
    stem = f"{d:%m-%d}"
    folder = IMAGES_DIR / stem
    if folder.is_dir():
        return sorted((p for p in folder.iterdir()
                       if p.is_file() and p.suffix.lower() in IMAGE_EXTS and not p.name.startswith(".")),
                      key=lambda p: p.name.lower())
    if IMAGES_DIR.exists():
        return [p for p in sorted(IMAGES_DIR.iterdir())
                if p.is_file() and p.stem == stem and p.suffix.lower() in IMAGE_EXTS]
    return []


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
def _is_email(v: str) -> bool:
    v = v.strip()
    return " " not in v and v.count("@") == 1 and "." in v.split("@")[-1]


def _emails_from_rows(rows: list[list[str]]) -> list[str]:
    """응답 시트에서 이메일 컬럼을 찾아 주소 목록을 뽑는다.
    Tally/구글폼 시트를 그대로 쓸 수 있게, 헤더에 '이메일/email/메일'이 들어간 컬럼 중
    실제 이메일 값이 가장 많은 컬럼을 고른다. (헤더로 못 찾으면 값만 보고 고름)
    EMAIL_COLUMN 환경변수로 헤더 이름을 직접 지정할 수도 있다."""
    if not rows:
        return []
    header = [h.strip().lower() for h in rows[0]]
    body = rows[1:]

    def score(i: int) -> int:
        return sum(1 for r in body if i < len(r) and _is_email(r[i]))

    forced = os.getenv("EMAIL_COLUMN", "").strip().lower()
    if forced:
        if forced not in header:
            raise SystemExit(f"EMAIL_COLUMN '{forced}' 컬럼이 없습니다. 헤더: {rows[0]}")
        col = header.index(forced)
    else:
        named = [i for i, h in enumerate(header) if "email" in h or "이메일" in h or "메일" in h]
        candidates = named or list(range(len(header)))
        col = max(candidates, key=score, default=None)
        if col is None or (not named and score(col) == 0):
            if not body:
                return []
            raise SystemExit(f"이메일 컬럼을 찾지 못했습니다. 헤더: {rows[0]}")
    return [r[col].strip().lower() for r in body if col < len(r) and _is_email(r[col])]


def _read_csv(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def _tally_emails(form_id: str, api_key: str) -> list[str]:
    """Tally API로 폼의 완료된 응답에서 이메일을 읽는다.
    GET https://api.tally.so/forms/{formId}/submissions (최대 500개씩 페이지네이션)"""
    import urllib.request
    import urllib.error

    emails: list[str] = []
    page = 1
    while True:
        url = f"https://api.tally.so/forms/{form_id}/submissions?filter=completed&limit=500&page={page}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}",
                                                   "Accept": "application/json",
                                                   "User-Agent": "advent-mailer"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            hint = {401: "API 키 확인", 403: "API 키 권한 확인", 404: "폼 ID 확인"}.get(e.code, "")
            raise SystemExit(f"Tally API 오류 {e.code} (form {form_id}) {hint}")

        email_qids = {q["id"] for q in data.get("questions", []) if q.get("type") == "INPUT_EMAIL"}
        for sub in data.get("submissions", []):
            for resp in sub.get("responses", []):
                ans = resp.get("answer")
                if not isinstance(ans, str) or not _is_email(ans):
                    continue
                # 이메일 질문이 있으면 그 답만, 없으면 이메일 형식인 답을 사용
                if not email_qids or resp.get("questionId") in email_qids:
                    emails.append(ans.strip().lower())
                    break
        if not data.get("hasMore"):
            break
        page += 1
    return emails


def load_subscribers() -> list[str]:
    tally_key = os.getenv("TALLY_API_KEY")
    sheet_id = os.getenv("SHEET_ID")
    if tally_key:
        subs = _tally_emails(os.environ["TALLY_SUBSCRIBE_FORM_ID"], tally_key)
        unsub_form = os.getenv("TALLY_UNSUBSCRIBE_FORM_ID", "")
        if unsub_form:
            unsubs = _tally_emails(unsub_form, tally_key)
        else:
            print("⚠ 수신거부 폼이 설정되지 않았습니다 (TALLY_UNSUBSCRIBE_FORM_ID).")
            unsubs = []
    elif sheet_id:
        import gspread  # 구글 시트 사용할 때만 필요

        gc = gspread.service_account_from_dict(json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]))

        def read_tab(spreadsheet_id: str, tab: str) -> list[list[str]]:
            """tab을 비우면 첫 번째 탭을 읽는다 (Tally가 만든 시트는 탭이 하나)."""
            sh = gc.open_by_key(spreadsheet_id)
            ws = sh.worksheet(tab) if tab else sh.sheet1
            return ws.get_all_values()

        subs = _emails_from_rows(read_tab(sheet_id, os.getenv("SUBSCRIBE_TAB", "")))

        # 수신거부: Tally는 폼마다 시트가 따로 생기므로 별도 ID. 비우면 같은 시트의 탭에서 찾음.
        unsub_id = os.getenv("UNSUBSCRIBE_SHEET_ID") or ""
        unsub_tab = os.getenv("UNSUBSCRIBE_TAB", "")
        if unsub_id:
            unsubs = _emails_from_rows(read_tab(unsub_id, unsub_tab))
        elif unsub_tab:
            try:
                unsubs = _emails_from_rows(read_tab(sheet_id, unsub_tab))
            except gspread.WorksheetNotFound:
                print(f"⚠ 수신거부 탭 '{unsub_tab}'을 찾지 못해 수신거부 없이 진행합니다.")
                unsubs = []
        else:
            print("⚠ 수신거부 시트가 설정되지 않았습니다 (UNSUBSCRIBE_SHEET_ID).")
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
TEMPLATES_DIR = ROOT / "templates"
_LOOP = re.compile(r"\{\{#images\}\}(.*?)\{\{/images\}\}", re.S)
_IF = re.compile(r"\{\{([#^])(\w+)\}\}(.*?)\{\{/\2\}\}", re.S)
_VAR = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def render(tpl: str, ctx: dict, escape: bool = True) -> str:
    """아주 작은 템플릿 엔진.
    {{name}}              값 출력 (HTML 이스케이프)
    {{#name}}...{{/name}} 값이 있을 때만 표시   {{^name}}...{{/name}} 값이 없을 때만 표시
    {{#images}}...{{/images}} 이미지마다 반복 ({{src}}, {{index}} 사용)"""
    def loop(m):
        return "".join(render(m.group(1), {**ctx, **img}, escape) for img in ctx.get("images", []))
    tpl = _LOOP.sub(loop, tpl)
    while _IF.search(tpl):
        tpl = _IF.sub(lambda m: m.group(3) if bool(ctx.get(m.group(2))) == (m.group(1) == "#") else "", tpl)

    def var(m):
        v = ctx.get(m.group(1), "")
        v = "" if v is None else str(v)
        return html.escape(v) if escape else v
    return _VAR.sub(var, tpl)


def template_context(d: date, n_images: int, caption: dict) -> dict:
    return {
        "service_name": SERVICE_NAME,
        "day": (d - START_DATE).days + 1,
        "total_days": (END_DATE - START_DATE).days + 1,
        "date": f"{d.month}월 {d.day}일",
        "weekday": "월화수목금토일"[d.weekday()],
        "title": (caption.get("title") or "").strip() or f"{d.month}월 {d.day}일의 배경화면",
        "message": (caption.get("message") or "").strip(),
        "image_count": n_images,
        "multiple": n_images > 1,
        "unsubscribe_url": os.getenv("UNSUBSCRIBE_URL", ""),
    }


def _tpl(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


def render_parts(ctx: dict, image_srcs: list[str]) -> tuple[str, str, str]:
    """(제목, 텍스트 본문, HTML 본문)"""
    subject = render(_tpl("subject.txt"), ctx, escape=False).strip().splitlines()[0]
    text = render(_tpl("email.txt"), ctx, escape=False)
    html_ctx = {**ctx, "images": [{"src": s, "index": i} for i, s in enumerate(image_srcs, 1)]}
    # 템플릿 안의 <!-- 설명 주석 -->은 메일에 넣지 않는다
    body = render(re.sub(r"<!--.*?-->\s*", "", _tpl("email.html"), flags=re.S), html_ctx)
    return subject, text, body


def build_message(d: date, imgs: list[Path], previews: list[bytes], to: str, caption: dict) -> EmailMessage:
    ctx = template_context(d, len(imgs), caption)
    cids = [make_msgid(domain="wallpaper.local") for _ in imgs]
    subject, text, body = render_parts(ctx, [f"cid:{c[1:-1]}" for c in cids])

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((os.getenv("FROM_NAME") or SERVICE_NAME, os.environ["FROM_EMAIL"]))
    msg["To"] = to
    if ctx["unsubscribe_url"]:
        msg["List-Unsubscribe"] = f"<{ctx['unsubscribe_url']}>"

    msg.set_content(text)
    msg.add_alternative(body, subtype="html")
    html_part = msg.get_payload()[1]
    for prev, c in zip(previews, cids):
        html_part.add_related(prev, "image", "jpeg", cid=c)

    n = len(imgs)
    for i, img in enumerate(imgs, 1):
        maintype, subtype = IMAGE_EXTS[img.suffix.lower()]
        suffix = f"_{i:02d}" if n > 1 else ""
        msg.add_attachment(img.read_bytes(), maintype=maintype, subtype=subtype,
                           filename=f"wallpaper_{d:%Y%m%d}{suffix}{img.suffix.lower()}")
    return msg


def write_preview(d: date, imgs: list[Path], previews: list[bytes], caption: dict) -> Path:
    """브라우저로 열어볼 수 있는 미리보기 HTML (이미지 내장)."""
    import base64
    ctx = template_context(d, len(imgs), caption)
    srcs = ["data:image/jpeg;base64," + base64.b64encode(p).decode() for p in previews]
    subject, _, body = render_parts(ctx, srcs)
    banner = (f'<div style="font:13px sans-serif;background:#222;color:#fff;padding:8px 12px">'
              f'제목: {html.escape(subject)}</div>')
    out_dir = ROOT / "preview"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{d:%m-%d}.html"
    body = re.sub(r"(<body[^>]*>)", lambda m: m.group(1) + banner, body, count=1)
    out.write_text(body, encoding="utf-8")
    return out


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
        imgs = find_images(d)
        if not imgs:
            missing.append(f"{d:%m-%d}")
        else:
            total_mb = 0.0
            for img in imgs:
                mb = img.stat().st_size / 1024 / 1024
                total_mb += mb
                try:
                    with Image.open(img) as im:
                        w, h = ImageOps.exif_transpose(im).size
                except Exception as e:
                    warnings.append(f"{d:%m-%d}/{img.name}: 이미지를 열 수 없음 ({e})")
                    continue
                if w > h:
                    warnings.append(f"{d:%m-%d}/{img.name}: 가로 이미지 {w}x{h}")
                if h < 1600:
                    warnings.append(f"{d:%m-%d}/{img.name}: 해상도 낮음 {w}x{h}")
            if total_mb > MAX_DAY_MB:
                warnings.append(f"{d:%m-%d}: 하루 합계 {total_mb:.1f}MB — {MAX_DAY_MB}MB 이하로 줄여야 발송됨")
            cap = captions.get(f"{d:%m-%d}", {}).get("title", "")
            print(f"  {d:%m-%d}  {len(imgs)}장  {total_mb:5.1f}MB  {cap}")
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
    ap.add_argument("--preview", action="store_true", help="preview/MM-DD.html 생성 (브라우저로 열기)")
    args = ap.parse_args()

    if args.check:
        return check_all()

    d = date.fromisoformat(args.date) if args.date else datetime.now(KST).date()
    if not (START_DATE <= d <= END_DATE) and not args.to:
        print(f"{d}: 발송 기간({START_DATE}~{END_DATE})이 아니므로 건너뜀")
        return 0

    imgs = find_images(d)
    if not imgs:
        print(f"✗ images/{d:%m-%d}/ 폴더에 이미지가 없습니다.", file=sys.stderr)
        folder = IMAGES_DIR / f"{d:%m-%d}"
        others = [p.name for p in folder.iterdir() if p.name != ".gitkeep"] if folder.is_dir() else []
        if others:
            print(f"  폴더 안 파일(지원 형식 아님): {others} — jpg/jpeg/png/webp만 보낼 수 있어요", file=sys.stderr)
        if os.getenv("GITHUB_SHA"):
            print(f"  실행 커밋: {os.environ['GITHUB_SHA'][:7]} — 이미지를 올린 뒤라면 Re-run 말고 Run workflow로 새로 실행하세요",
                  file=sys.stderr)
        return 1
    total_mb = sum(p.stat().st_size for p in imgs) / 1024 / 1024
    if total_mb > MAX_DAY_MB:
        print(f"✗ {d:%m-%d} 이미지 합계 {total_mb:.1f}MB — {MAX_DAY_MB}MB 이하로 줄여주세요.", file=sys.stderr)
        return 1

    caption = load_captions().get(f"{d:%m-%d}", {})
    previews = [make_preview(p) for p in imgs]

    if args.preview:
        out = write_preview(d, imgs, previews, caption)
        print(f"미리보기: {out.relative_to(ROOT)} (브라우저로 여세요)")
        return 0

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

    print(f"{d} | {len(imgs)}장 ({', '.join(p.name for p in imgs)}) {total_mb:.1f}MB | 대상 {len(recipients)}명")
    if len(recipients) > 450 and os.getenv("SMTP_HOST", "smtp.gmail.com") == "smtp.gmail.com":
        print("⚠ Gmail 일일 발송 한도(약 500건)에 가깝습니다. README의 '구독자가 많아지면' 참고.")
    if args.dry_run:
        for e in recipients[:20]:
            print("  -", e)
        if len(recipients) > 20:
            print(f"  ... 외 {len(recipients) - 20}명")
        out = ROOT / f"preview_{d:%m-%d}.eml"
        os.environ.setdefault("FROM_EMAIL", "preview@example.com")
        out.write_bytes(bytes(build_message(d, imgs, previews, "preview@example.com", caption)))
        print(f"미리보기 메일 저장: {out.name} (메일 앱으로 열어보세요)")
        return 0

    interval = float(os.getenv("SEND_INTERVAL", "1.0"))
    mailer, ok, failed = Mailer(), 0, []
    try:
        for i, to in enumerate(recipients, 1):
            try:
                mailer.send(build_message(d, imgs, previews, to, caption))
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
