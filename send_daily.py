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


INLINE_ORIGINAL_MAX_MB = 1.5   # 이보다 작은 원본은 본문에도 원본 그대로
INLINE_BUDGET_MB = 10          # 하루 원본 합계가 이 이하일 때만 원본 그대로 넣음 (메일 25MB 한도)


def make_preview(path: Path, allow_original: bool = True) -> tuple[bytes, str]:
    """메일 본문용 이미지 → (bytes, 'jpeg'|'png').
    작은 원본은 화질 그대로 쓰고, 큰 이미지는 너비 1080px 고화질 JPEG로 줄인다. 비율은 항상 원본 그대로."""
    with Image.open(path) as im:
        fmt = (im.format or "").upper()
        rotated = im.getexif().get(0x0112, 1) not in (1, None)   # EXIF 회전 정보가 있으면 다시 저장
        small = path.stat().st_size <= INLINE_ORIGINAL_MAX_MB * 1024 * 1024
        if allow_original and small and not rotated and fmt in ("JPEG", "PNG"):
            return path.read_bytes(), fmt.lower()
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((1080, 4000))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90, optimize=True)
        return buf.getvalue(), "jpeg"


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
    """구독자 목록. Tally API > 구글 시트 > subscribers.csv 순으로 사용.
    구독 취소한 사람은 Tally에서 해당 응답을 삭제하면 다음 발송부터 빠진다."""
    tally_key = os.getenv("TALLY_API_KEY")
    sheet_id = os.getenv("SHEET_ID")
    if tally_key:
        subs = _tally_emails(os.environ["TALLY_SUBSCRIBE_FORM_ID"], tally_key)
    elif sheet_id:
        import gspread  # 구글 시트 사용할 때만 필요

        gc = gspread.service_account_from_dict(json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]))
        sh = gc.open_by_key(sheet_id)
        tab = os.getenv("SUBSCRIBE_TAB", "")
        subs = _emails_from_rows((sh.worksheet(tab) if tab else sh.sheet1).get_all_values())
    else:
        subs = _emails_from_rows(_read_csv(ROOT / "subscribers.csv"))

    seen, result = set(), []
    for e in subs:  # 순서 유지 + 중복 제거
        if e not in seen:
            seen.add(e)
            result.append(e)
    return result


# ---------------------------------------------------------------- 메일
TEMPLATES_DIR = ROOT / "templates"
_SECTION = re.compile(r"\{\{([#^])(\w+)\}\}(.*?)\{\{/\2\}\}", re.S)
_VAR = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def render(tpl: str, ctx: dict, escape: bool = True) -> str:
    """아주 작은 템플릿 엔진.
    {{name}}              값 출력 (HTML 이스케이프)
    {{#name}}...{{/name}} 값이 있을 때만 표시 / 값이 목록이면 항목마다 반복
    {{^name}}...{{/name}} 값이 없을 때만 표시"""
    def section(m):
        kind, key, inner = m.groups()
        v = ctx.get(key)
        if kind == "#" and isinstance(v, list):
            return "".join(render(inner, {**ctx, **item}, escape) for item in v)
        return render(inner, ctx, escape) if bool(v) == (kind == "#") else ""
    tpl = _SECTION.sub(section, tpl)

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
        "day_label": f"Day {(d - START_DATE).days + 1} / {(END_DATE - START_DATE).days + 1}",
        "image_count": n_images,
        "multiple": n_images > 1,
    }


def _tpl(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


SCRIPT_FONT = ROOT / os.getenv("SCRIPT_FONT", "fonts/GreatVibes-Regular.woff")
SCRIPT_COLOR = os.getenv("SCRIPT_COLOR", "#2b2b2b")


def make_script_image(text: str, px: int = 54) -> tuple[bytes, int]:
    """필기체 글자를 투명 PNG로 그린다 (메일 앱은 웹폰트를 못 쓰므로 이미지로).
    레티나용으로 3배 크기로 그리고, 표시 너비(px)를 함께 돌려준다."""
    from PIL import ImageDraw, ImageFont
    scale = 3
    font = ImageFont.truetype(str(SCRIPT_FONT), px * scale)
    l, t, r, b = ImageDraw.Draw(Image.new("L", (1, 1))).textbbox((0, 0), text, font=font)
    pad = 6 * scale
    im = Image.new("RGBA", (r - l + pad * 2, b - t + pad * 2), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((pad - l, pad - t), text, font=font, fill=SCRIPT_COLOR)
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return buf.getvalue(), im.width // scale


def image_ratio(path: Path) -> float:
    """가로/세로 비율 (EXIF 회전 반영)."""
    with Image.open(path) as im:
        w, h = im.size
        if im.getexif().get(0x0112, 1) in (5, 6, 7, 8):
            w, h = h, w
    return w / h if h else 1.0


ROW_TARGET = float(os.getenv("ROW_TARGET") or "1.1")   # 한 줄의 목표 '비율 합' (클수록 한 줄에 더 많이, 작게)


def justify_rows(ratios: list[float], target: float = ROW_TARGET) -> list[list[int]]:
    """사진 앱처럼 줄마다 높이를 맞춰 가로를 꽉 채우는 배치.
    순서를 유지한 채, 각 줄의 비율 합이 target에 최대한 가깝도록 나눈다 (DP).
    마지막 줄은 모자라도 벌점 없음 (대신 늘리지 않고 가운데 정렬)."""
    n = len(ratios)
    best = [0.0] + [float("inf")] * n
    cut = [0] * (n + 1)
    for j in range(1, n + 1):
        total = 0.0
        for i in range(j, 0, -1):
            total += ratios[i - 1]
            if j - i + 1 > 4:   # 한 줄 최대 4장
                break
            under = j == n and total < target
            cost = 0.0 if under else (total - target) ** 2
            if best[i - 1] + cost < best[j]:
                best[j], cut[j] = best[i - 1] + cost, i - 1
    rows, j = [], n
    while j > 0:
        rows.append(list(range(cut[j], j)))
        j = cut[j]
    return rows[::-1]


def render_parts(ctx: dict, image_srcs: list[str], ratios: list[float] | None = None) -> tuple[str, str, str]:
    """(제목, 텍스트 본문, HTML 본문)"""
    subject = render(_tpl("subject.txt"), ctx, escape=False).strip().splitlines()[0]
    text = render(_tpl("email.txt"), ctx, escape=False)
    images = [{"src": s, "index": i} for i, s in enumerate(image_srcs, 1)]
    ratios = ratios or [1.0] * len(images)
    rows = []
    groups = justify_rows(ratios)
    for k, idx in enumerate(groups):
        total = sum(ratios[i] for i in idx)
        cells = []
        if k == len(groups) - 1 and total < ROW_TARGET:  # 모자란 마지막 줄은 늘리지 않고 가운데 정렬
            pad = (ROW_TARGET - total) / 2
            cells.append({"src": "", "w": round(pad / ROW_TARGET * 100, 2)})
            total = ROW_TARGET
        for i in idx:
            cells.append({**images[i], "w": round(ratios[i] / total * 100, 2)})
        if cells[0]["src"] == "":
            cells.append({"src": "", "w": cells[0]["w"]})
        rows.append({"cells": cells})
    html_ctx = {**ctx, "images": images, "rows": rows}
    # 템플릿 안의 <!-- 설명 주석 -->은 메일에 넣지 않는다
    body = render(re.sub(r"<!--.*?-->\s*", "", _tpl("email.html"), flags=re.S), html_ctx)
    return subject, text, body


def build_message(d: date, imgs: list[Path], previews: list[tuple[bytes, str]], to: str, caption: dict) -> EmailMessage:
    ctx = template_context(d, len(imgs), caption)
    cids = [make_msgid(domain="wallpaper.local") for _ in imgs]
    day_png, day_w = make_script_image(ctx["day_label"])
    day_cid = make_msgid(domain="wallpaper.local")
    ctx.update(day_src=f"cid:{day_cid[1:-1]}", day_width=day_w)
    subject, text, body = render_parts(ctx, [f"cid:{c[1:-1]}" for c in cids], [image_ratio(p) for p in imgs])

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((os.getenv("FROM_NAME") or SERVICE_NAME, os.environ["FROM_EMAIL"]))
    msg["To"] = to
    # 메일 앱의 '구독 취소' 버튼 → 보낸 주소로 메일이 오게 함
    msg["List-Unsubscribe"] = f"<mailto:{os.environ['FROM_EMAIL']}?subject=unsubscribe>"

    msg.set_content(text)
    msg.add_alternative(body, subtype="html")
    html_part = msg.get_payload()[1]
    html_part.add_related(day_png, "image", "png", cid=day_cid)
    for (prev, sub), c in zip(previews, cids):
        html_part.add_related(prev, "image", sub, cid=c)

    n = len(imgs)
    for i, img in enumerate(imgs, 1):
        maintype, subtype = IMAGE_EXTS[img.suffix.lower()]
        suffix = f"_{i:02d}" if n > 1 else ""
        msg.add_attachment(img.read_bytes(), maintype=maintype, subtype=subtype,
                           filename=f"wallpaper_{d:%Y%m%d}{suffix}{img.suffix.lower()}")
    return msg


def write_preview(d: date, imgs: list[Path], previews: list[tuple[bytes, str]], caption: dict) -> Path:
    """브라우저로 열어볼 수 있는 미리보기 HTML (이미지 내장)."""
    import base64
    ctx = template_context(d, len(imgs), caption)
    srcs = [f"data:image/{sub};base64," + base64.b64encode(b).decode() for b, sub in previews]
    day_png, day_w = make_script_image(ctx["day_label"])
    ctx.update(day_src="data:image/png;base64," + base64.b64encode(day_png).decode(), day_width=day_w)
    subject, _, body = render_parts(ctx, srcs, [image_ratio(p) for p in imgs])
    banner = (f'<div style="font:13px sans-serif;background:#222;color:#fff;padding:8px 12px">'
              f'제목: {html.escape(subject)}</div>')
    out_dir = ROOT / "preview"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{d:%m-%d}.html"
    body = re.sub(r"(<body[^>]*>)", lambda m: m.group(1) + banner, body, count=1)
    out.write_text(body, encoding="utf-8")
    return out


SENT_DIR = ROOT / "sent_log"


class SendLog:
    """누구에게 보냈는지 기록만 한다 (중복 발송 방지에는 쓰지 않음).
    sent_log/2026-12-01.csv 에 실행할 때마다 한 줄씩 덧붙인다."""

    def __init__(self, d: date, test: bool):
        SENT_DIR.mkdir(exist_ok=True)
        self.path = SENT_DIR / f"{d.isoformat()}.csv"
        self.mode = "test" if test else "send"
        if not self.path.exists():
            self.path.write_text("sent_at,email,result,mode,detail\n", encoding="utf-8")

    def write(self, email: str, result: str, detail: str = ""):
        row = [datetime.now(KST).isoformat(timespec="seconds"), email, result, self.mode, detail]
        with self.path.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(row)


class SMTPSetupError(Exception):
    pass


class Mailer:
    """SMTP 연결을 재사용하고, 끊기면 한 번 재연결한다."""

    def __init__(self):
        self.host = (os.getenv("SMTP_HOST") or "smtp.gmail.com").strip()
        self.port = int(os.getenv("SMTP_PORT") or "465")
        self.user = (os.getenv("SMTP_USER") or "").strip()
        # 구글 앱 비밀번호는 'abcd efgh ijkl mnop'처럼 보이지만 공백 없이 써야 함
        self.password = re.sub(r"\s+", "", os.getenv("SMTP_PASSWORD") or "")
        self.conn: smtplib.SMTP | None = None
        self._check_settings()

    def _check_settings(self):
        problems = []
        if not self.user:
            problems.append("SMTP_USER가 비어 있습니다 (Secrets 이름 오타 확인)")
        elif "@" not in self.user:
            problems.append(f"SMTP_USER가 이메일 주소 형식이 아닙니다 ({len(self.user)}자)")
        if not self.password:
            problems.append("SMTP_PASSWORD가 비어 있습니다 (Secrets 이름 오타 확인)")
        elif not self.password.isascii():
            problems.append("SMTP_PASSWORD에 영문/숫자 외 문자가 있습니다 (한글 입력 상태로 붙여넣었는지 확인)")
        elif self.host == "smtp.gmail.com" and len(self.password) != 16:
            problems.append(f"Gmail 앱 비밀번호는 16자인데 {len(self.password)}자입니다 "
                            "(구글 계정 로그인 비밀번호가 아니라 '앱 비밀번호'를 넣어야 합니다)")
        if not os.getenv("FROM_EMAIL"):
            problems.append("FROM_EMAIL이 비어 있습니다")
        masked = self.user[:2] + "***@" + self.user.split("@")[-1] if "@" in self.user else "(없음)"
        print(f"SMTP 설정: {self.host}:{self.port} / 계정 {masked} / 비밀번호 {len(self.password)}자")
        if problems:
            raise SMTPSetupError("\n".join("  - " + p for p in problems))

    def _open(self, port: int):
        ctx = ssl.create_default_context()
        if port == 465:
            conn = smtplib.SMTP_SSL(self.host, port, context=ctx, timeout=60)
        else:
            conn = smtplib.SMTP(self.host, port, timeout=60)
            conn.starttls(context=ctx)
        conn.login(self.user, self.password)
        return conn

    def connect(self):
        try:
            self.conn = self._open(self.port)
            return
        except smtplib.SMTPAuthenticationError as e:
            raise SMTPSetupError(self._auth_hint(e)) from None
        except (smtplib.SMTPServerDisconnected, ConnectionError, OSError) as e:
            first = e
        # Gmail은 465가 막히면 587(STARTTLS)로 재시도
        alt = 587 if self.port == 465 else None
        if alt:
            print(f"  {self.port} 포트 로그인 실패({first.__class__.__name__}) → {alt} 포트로 재시도")
            try:
                self.conn = self._open(alt)
                self.port = alt
                return
            except smtplib.SMTPAuthenticationError as e:
                raise SMTPSetupError(self._auth_hint(e)) from None
            except (smtplib.SMTPServerDisconnected, ConnectionError, OSError) as e:
                first = e
        raise SMTPSetupError(
            f"  - SMTP 서버가 로그인 중 연결을 끊었습니다 ({first})\n"
            "  - 대부분 비밀번호 문제입니다: 2단계 인증을 켠 계정에서 만든 '앱 비밀번호'인지,\n"
            "    SMTP_USER가 그 앱 비밀번호를 만든 계정과 같은 주소인지 확인하세요\n"
            "  - 회사/학교(Workspace) 계정이면 관리자가 SMTP를 막았을 수 있습니다 → 개인 Gmail로 시도")

    @staticmethod
    def _auth_hint(e: smtplib.SMTPAuthenticationError) -> str:
        msg = e.smtp_error.decode(errors="ignore") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
        return (f"  - 로그인 거부 ({e.smtp_code}): {msg.strip()}\n"
                "  - Gmail이면 https://myaccount.google.com/apppasswords 에서 앱 비밀번호를 새로 만들어\n"
                "    SMTP_PASSWORD에 다시 넣으세요 (SMTP_USER는 그 계정 주소)")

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
    allow_original = total_mb <= INLINE_BUDGET_MB
    previews = [make_preview(p, allow_original) for p in imgs]

    if args.preview:
        out = write_preview(d, imgs, previews, caption)
        print(f"미리보기: {out.relative_to(ROOT)} (브라우저로 여세요)")
        return 0

    recipients = [args.to.strip()] if args.to else load_subscribers()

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

    if not recipients:
        print("보낼 대상이 없습니다.")
        return 0

    interval = float(os.getenv("SEND_INTERVAL", "1.0"))
    try:
        mailer = Mailer()
        mailer.connect()  # 보내기 전에 로그인부터 확인
    except SMTPSetupError as e:
        print("✗ 메일 서버 로그인 실패\n" + str(e), file=sys.stderr)
        return 1
    print("  로그인 성공")
    ok, failed = 0, []
    log = SendLog(d, test=bool(args.to))
    try:
        for i, to in enumerate(recipients, 1):
            try:
                mailer.send(build_message(d, imgs, previews, to, caption))
                ok += 1
                log.write(to, "ok")
                print(f"  [{i}/{len(recipients)}] ✓ {to}")
            except smtplib.SMTPRecipientsRefused:
                failed.append(to)
                log.write(to, "fail", "주소 거부")
                print(f"  [{i}/{len(recipients)}] ✗ {to} (주소 거부)")
            except smtplib.SMTPDataError as e:
                # 한도 초과 등 — 더 보내도 실패하므로 중단.
                print(f"  ✗ SMTP 오류로 중단: {e}", file=sys.stderr)
                for rest in recipients[i - 1:]:
                    log.write(rest, "fail", f"SMTP {e.smtp_code} 중단")
                failed.extend(recipients[i - 1:])
                break
            time.sleep(interval)
    finally:
        mailer.close()

    print(f"\n완료: 성공 {ok}, 실패 {len(failed)}  (기록: {log.path.relative_to(ROOT)})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
