# -*- coding: utf-8 -*-
"""
코레일 전자조달시스템(https://ebid.korail.com) 입찰공고 파서.

경로 1: 입찰정보 → 물품 → 내자/외자 → 입찰공고  (/goods/inList.do)
        RFC 'ZMME_EBID_INFO_0009F' → ET_ZSMMEEBID0083, 'description' = 입찰공고명
경로 2: 입찰정보 → 사전공개 → 물품규격            (/plan/specList.do)
        RFC 'ZMME_EBID_INFO_0004' → ET_ZSMMM1007,   'prdnm' = 공개건명
  - 두 화면 모두 POST /comnRfc.do 로 서버 RFC(SAP) 를 호출해 JSON 을 받는다.
  - 키워드가 포함된 항목을 두 경로에서 모두 찾아 메일로 보낸다.

주의:
  - 공고일(I_ERDAT_FR / I_ERDAT_TO)은 필수이며 최대 90일 범위만 조회된다.
  - 외부 라이브러리 없이 표준 라이브러리만 사용한다.

실행:  python web.py                # 기본 키워드(차륜/차축/온수통) 최근 7일 내자+외자 검색
       python web.py 차륜 온수통    # 키워드 지정
   → 하단 Gmail 설정(GMAIL_USER/GMAIL_APP_PASSWORD/MAIL_TO)이 채워져 있으면
     결과를 해당 메일로 자동 발송한다.
"""

import json
import os
import sys
import smtplib
import urllib.request
import urllib.parse
import http.cookiejar
from datetime import date, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formatdate
from email.header import Header

BASE = "https://ebid.korail.com"
LIST_PAGE = BASE + "/goods/inList.do"     # 물품(내자) 입찰공고 화면
RFC_URL = BASE + "/comnRfc.do"            # RFC 호출 엔드포인트
RFC_FUNC = "ZMME_EBID_INFO_0009F"         # 물품 입찰공고 목록 조회 함수
RESULT_TABLE = "ET_ZSMMEEBID0083"         # 응답에서 목록이 담기는 테이블명

# 공고구분 코드(I_ZZBIDTYPECODE): 메뉴 진입 시 서버가 주입하는 값.
#   "1" = 물품 내자,  "9" = 물품 외자   (빈값이면 아무것도 조회되지 않음!)
BIDTYPE_NAEJA = "1"   # 내자
BIDTYPE_OEJA = "9"    # 외자
BIDTYPE_NAMES = {BIDTYPE_NAEJA: "내자", BIDTYPE_OEJA: "외자"}

# 상세페이지 링크 (GET 으로도 열린다: zzbidinv/zzstnum/erdat 를 넘긴다)
DETAIL_URL = BASE + "/goods/inDetail.do?zzbidinv={inv}&zzstnum={st}&erdat={er}"

# ── 사전공개(물품규격) ─ 입찰정보 > 사전공개 > 물품규격 ──────────────────────
SPEC_PAGE = BASE + "/plan/specList.do"        # 물품규격 사전공개 화면
SPEC_RFC_FUNC = "ZMME_EBID_INFO_0004"         # 사전공개 목록 조회 함수
SPEC_RESULT_TABLE = "ET_ZSMMM1007"            # 결과 테이블
SPEC_DETAIL_URL = BASE + "/plan/specDetail.do?doknr={doknr}&poart={poart}"
# 계약구분(I_POART): "A"=ALL(내자+외자), "1"=내자, "2"=외자
SPEC_POART_ALL = "A"

# 기본 검색 키워드 (입찰공고명/공개건명에 아래 단어가 포함되면 매칭)
KEYWORDS = ["차륜", "차축", "온수통"]

# ────────────────────────────────────────────────────────────────────────
# Gmail 발송 설정 ─ 여기를 채우거나, 환경변수로 넣으세요.
#   ※ Gmail 은 "앱 비밀번호"가 필요합니다(일반 비밀번호 불가).
#     1) Google 계정 > 보안 > 2단계 인증 사용 설정
#     2) 보안 > 앱 비밀번호 생성 → 16자리 발급 → 아래 GMAIL_APP_PASSWORD 에 입력
#   환경변수:  GMAIL_USER / GMAIL_APP_PASSWORD / MAIL_TO
# ────────────────────────────────────────────────────────────────────────
# 비밀값은 config.py(→ 환경변수 / local_settings.py)에서 읽습니다. 여기에 직접 넣지 마세요.
import config
GMAIL_USER = config.KORAIL_GMAIL_USER                 # 보내는 Gmail 주소
GMAIL_APP_PASSWORD = config.KORAIL_GMAIL_APP_PASSWORD  # 앱 비밀번호 16자리
MAIL_TO = config.KORAIL_MAIL_TO                        # 받는 사람(콤마 구분, 여러 명)
SMTP_HOST = "smtp.gmail.com" #gmail서버
SMTP_PORT = 465   # SSL

# 이미 메일로 보낸 공고를 공고번호(zzbidinv)로 기록하는 로컬 로그 파일.
# (스크립트와 같은 폴더에 생성)
SENT_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sent_bids.json")

# 응답 각 행 필드 -> 사람이 읽는 컬럼명 (그리드 컬럼 정의 기준)
COLUMNS = [
    ("zzbidinv",     "입찰공고번호"),
    ("zzstnum",      "차수"),
    ("description",  "입찰공고명"),
    ("zzctrmethod_t", "계약방법"),
    ("zzbid_sdat",   "입찰시작일"),
    ("zzbid_edat",   "입찰마감일"),
    ("zzbid_erdat",  "공고일"),
    ("state",        "진행상태"),
]


def _make_opener():
    """쿠키(세션)를 유지하는 urllib opener 생성."""
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [
        ("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"),
    ]
    return opener


def _add_param(name, value):
    """RFC 입력 파라미터 한 건 (JS fn_add_param 과 동일 포맷)."""
    return {"value_string": value, "name": name}


def fetch_bid_list(erdat_fr, erdat_to,
                   description="", bidinv="", ctr_method="", bsart="",
                   bidtype=BIDTYPE_NAEJA):
    """
    물품 입찰공고 목록을 조회해 행(dict) 리스트로 반환.

    erdat_fr / erdat_to : 공고일 범위 (YYYYMMDD 문자열, 필수, 최대 90일)
    description          : 입찰공고명 검색어(부분일치)
    bidinv              : 입찰공고번호
    ctr_method          : 계약방법 코드 (NBB=총액계약, RVB=단가계약, ''=전체)
    bsart               : 구매유형 코드 ('' = 전체)
    bidtype             : 공고구분 "1"=내자(기본), "9"=외자. 반드시 지정해야 하며
                          빈값이면 서버가 0건을 반환한다.
    null                : 빈값이면 클라이언트가 0건을 반환한다.
    """
    opener = _make_opener()

    # 1) 목록 화면을 먼저 GET 해서 세션 쿠키를 확보한다.
    opener.open(LIST_PAGE, timeout=30).read()

    # 2) RFC 입력 파라미터 구성 (화면 fnSearch() 와 동일)
    ptab = [
        _add_param("I_ZZBIDTYPECODE", bidtype),   # "1"=내자 / "9"=외자 (필수)
        _add_param("I_ZZCTRMETHOD", ctr_method),
        _add_param("I_BSART", bsart),
        _add_param("I_ZZBIDINV", bidinv),
        _add_param("I_DESCRIPTION", description),
        _add_param("I_ERDAT_FR", erdat_fr),
        _add_param("I_ERDAT_TO", erdat_to),
        _add_param("I_SDAT_FR", ""),
        _add_param("I_SDAT_TO", ""),
        _add_param("I_LIFNR", ""),
    ]
    finfo = {"ZFUNCNM": RFC_FUNC}

    body = urllib.parse.urlencode({
        "p": json.dumps(ptab, ensure_ascii=False),
        "fn": json.dumps(finfo, ensure_ascii=False),
    }).encode("utf-8")

    req = urllib.request.Request(RFC_URL, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")
    req.add_header("X-Requested-With", "XMLHttpRequest")
    req.add_header("Referer", LIST_PAGE)

    with opener.open(req, timeout=30) as resp:
        outer = json.loads(resp.read().decode("utf-8"))

    # 3) 응답 파싱: {"data": "<json문자열>"} -> {"itab":[{name,value}, ...]}
    inner = json.loads(outer["data"])
    itab = inner.get("itab", [])

    entries = {item.get("name"): item.get("value") for item in itab}

    # RFC 에러 체크
    if entries.get("E_SUBRC") == "E":
        raise RuntimeError(entries.get("E_MSG", "조회 실패"))

    rows = entries.get(RESULT_TABLE) or []
    return rows


def parse_bid_names(rows):
    """행 리스트에서 입찰공고명(description)만 뽑아 리스트로 반환."""
    return [r.get("description", "").strip() for r in rows]


def detail_link(row):
    """공고 행에서 상세페이지 링크(URL) 생성."""
    return DETAIL_URL.format(
        inv=row.get("zzbidinv", ""),
        st=row.get("zzstnum", ""),
        er=row.get("zzbid_erdat", ""),
    )


def find_bids_by_keywords(keywords, days=7, bidtypes=(BIDTYPE_NAEJA, BIDTYPE_OEJA)):
    """
    최근 `days`일 이내(공고일 기준) 입찰공고 중, 입찰공고명에 keywords 중
    하나라도 포함된 공고를 내자/외자 모두에서 찾아 '통합 항목' 리스트로 반환.
    gnd ah rhdrhfmf sowk/dhlwk ahendptj ckwdk 
    통합 항목(dict): id, source, category, title, keywords, meta, link
    """
    today = date.today()
    erdat_fr = (today - timedelta(days=days)).strftime("%Y%m%d")
    erdat_to = today.strftime("%Y%m%d")

    results = []
    seen = set()
    for bt in bidtypes:
        rows = fetch_bid_list(erdat_fr, erdat_to, bidtype=bt)
        for r in rows:
            name = (r.get("description") or "")
            hits = [k for k in keywords if k in name]
            if not hits:
                continue
            inv = r.get("zzbidinv", "")
            key = (inv, r.get("zzstnum"))
            if key in seen:
                continue
            seen.add(key)
            results.append({
                "id": inv,   # 로그 중복키(입찰공고번호)
                "source": "입찰공고",
                "category": BIDTYPE_NAMES.get(bt, bt),
                "title": name.strip(),
                "keywords": hits,
                "meta": (f"공고일 {r.get('zzbid_erdat','')} · "
                         f"입찰 {r.get('zzbid_sdat','')}~{r.get('zzbid_edat','')} · "
                         f"공고번호 {inv}"),
                "link": detail_link(r),
            })
    return results


def fetch_spec_list(dat_fr, dat_to, poart=SPEC_POART_ALL, prdnm=""):
    """물품규격 사전공개 목록을 조회해 행(dict) 리스트로 반환.

    dat_fr / dat_to : 접수일자 범위 (YYYYMMDD)
    poart           : 계약구분 "A"=ALL / "1"=내자 / "2"=외자
    prdnm           : 공개건명 검색어
    """
    opener = _make_opener()
    opener.open(SPEC_PAGE, timeout=30).read()

    ptab = [
        _add_param("I_POART", poart),
        _add_param("I_DOKNR", ""),
        _add_param("I_PERNM", ""),
        _add_param("I_PRDNM", prdnm),   # 공개건명 검색어
        _add_param("I_DAT_FR", dat_fr),  # 접수일자 from
        _add_param("I_DAT_TO", dat_to),  # 접수일자 to
    ]
    body = urllib.parse.urlencode({
        "p": json.dumps(ptab, ensure_ascii=False),
        "fn": json.dumps({"ZFUNCNM": SPEC_RFC_FUNC}, ensure_ascii=False),
    }).encode("utf-8")

    req = urllib.request.Request(RFC_URL, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")
    req.add_header("X-Requested-With", "XMLHttpRequest")
    req.add_header("Referer", SPEC_PAGE)

    with opener.open(req, timeout=30) as resp:
        outer = json.loads(resp.read().decode("utf-8"))

    inner = json.loads(outer["data"])
    entries = {i.get("name"): i.get("value") for i in inner.get("itab", [])}
    if entries.get("E_SUBRC") == "E":
        raise RuntimeError(entries.get("E_MSG", "사전공개 조회 실패"))
    return entries.get(SPEC_RESULT_TABLE) or []


def spec_detail_link(row):
    return SPEC_DETAIL_URL.format(
        doknr=row.get("doknr", ""), poart=row.get("poart", ""))


def find_specs_by_keywords(keywords, days=7, poart=SPEC_POART_ALL):
    """
    최근 `days`일 이내(접수일자 기준) 물품규격 사전공개 중, 공개건명(prdnm)에
    keywords 중 하나라도 포함된 항목을 '통합 항목' 리스트로 반환.
    """
    today = date.today()
    dat_fr = (today - timedelta(days=days)).strftime("%Y%m%d")
    dat_to = today.strftime("%Y%m%d")

    results = []
    seen = set()
    rows = fetch_spec_list(dat_fr, dat_to, poart=poart)
    for r in rows:
        name = (r.get("prdnm") or "")
        hits = [k for k in keywords if k in name]
        if not hits:
            continue
        doknr = r.get("doknr", "")
        if doknr in seen:
            continue
        seen.add(doknr)
        results.append({
            "id": f"SPEC-{doknr}",   # 로그 중복키(문서번호)
            "source": "사전공개",
            "category": r.get("poart_txt", ""),
            "title": name.strip(),
            "keywords": hits,
            "meta": (f"접수일 {r.get('erdat','')} · {r.get('pqorg_txt','')} · "
                     f"문서번호 {doknr}"),
            "link": spec_detail_link(r),
        })
    return results


def build_email_bodies(items, keywords, days):
    """통합 매칭 항목으로 메일 본문(plain text, html) 두 가지를 만든다.

    items: find_bids_by_keywords / find_specs_by_keywords 가 돌려주는 통합 항목
           (id, source, category, title, keywords, meta, link)
    """
    subject = (f"[코레일] '{' / '.join(keywords)}' 신규 {len(items)}건 "
               f"(입찰공고+사전공개)")

    # 텍스트 본문
    lines = [f"키워드: {', '.join(keywords)}  (최근 입찰공고+사전공개)",
             f"신규 매칭: {len(items)}건", ""]
    for i, it in enumerate(items, 1):
        lines.append(f"{i}. [{it['source']}/{it['category']}] {it['title']}")
        lines.append(f"   {it['meta']}  · 매칭: {','.join(it['keywords'])}")
        lines.append(f"   {it['link']}")
        lines.append("")
    text = "\n".join(lines)

    # HTML 본문 (링크 클릭 가능)
    rows_html = []
    for i, it in enumerate(items, 1):
        rows_html.append(
            "<tr>"
            f"<td style='padding:6px 8px;border:1px solid #ddd;text-align:center;'>{i}</td>"
            f"<td style='padding:6px 8px;border:1px solid #ddd;white-space:nowrap;'>"
            f"{it['source']}<br><span style='color:#888;'>{it['category']}</span></td>"
            f"<td style='padding:6px 8px;border:1px solid #ddd;'>"
            f"<a href='{it['link']}'>{it['title']}</a></td>"
            f"<td style='padding:6px 8px;border:1px solid #ddd;font-size:12px;color:#555;'>{it['meta']}</td>"
            f"<td style='padding:6px 8px;border:1px solid #ddd;'>{','.join(it['keywords'])}</td>"
            "</tr>"
        )
    html = (
        "<div style='font-family:sans-serif;font-size:14px;'>"
        f"<p>키워드 <b>{', '.join(keywords)}</b> · 최근 {days}일 이내 · "
        f"입찰공고(내자+외자) + 사전공개(물품규격) · 신규 <b>{len(items)}건</b></p>"
        "<table style='border-collapse:collapse;'>"
        "<tr style='background:#f2f2f2;'>"
        "<th style='padding:6px 8px;border:1px solid #ddd;'>#</th>"
        "<th style='padding:6px 8px;border:1px solid #ddd;'>구분</th>"
        "<th style='padding:6px 8px;border:1px solid #ddd;'>건명(링크)</th>"
        "<th style='padding:6px 8px;border:1px solid #ddd;'>정보</th>"
        "<th style='padding:6px 8px;border:1px solid #ddd;'>매칭</th>"
        "</tr>" + "".join(rows_html) + "</table></div>"
    )
    return subject, text, html


def send_gmail(subject, text_body, html_body=None,
               user=None, app_password=None, to=None):
    """Gmail SMTP(SSL) 로 메일 발송."""
    user = user or GMAIL_USER
    app_password = app_password or GMAIL_APP_PASSWORD
    to = to or MAIL_TO
    if not (user and app_password and to):
        raise RuntimeError("Gmail 발송 정보가 비어 있습니다. "
                           "GMAIL_USER / GMAIL_APP_PASSWORD / MAIL_TO 를 채우세요.")

    recipients = [addr.strip() for addr in to.split(",") if addr.strip()]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = user
    msg["To"] = ", ".join(recipients)
    msg["Date"] = formatdate(localtime=True)
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    if html_body:
        msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as server:
        server.login(user, app_password)
        server.sendmail(user, recipients, msg.as_string())
    return recipients


def load_sent_log(path=SENT_LOG):
    """이미 발송한 공고 로그를 읽는다. {공고번호: {info}} 형태."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        # 로그가 깨졌으면 빈 상태로 시작(다음 저장 때 복구)
        return {}


def save_sent_log(sent, path=SENT_LOG):
    """발송 로그를 파일에 저장한다."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sent, f, ensure_ascii=False, indent=2)


def mark_sent(sent, items):
    """items(통합 항목)를 발송 로그(sent)에 고유 id 기준으로 추가한다."""
    stamp = date.today().strftime("%Y-%m-%d")
    for it in items:
        sent[it["id"]] = {
            "source": it["source"],
            "category": it["category"],
            "title": it["title"],
            "keywords": it["keywords"],
            "sent_at": stamp,
        }
    return sent


def default_date_range():
    """오늘 기준 최근 5일 공고일 범위 반환 (YYYYMMDD)."""
    today = date.today()
    return (today - timedelta(days=5)).strftime("%Y%m%d"), today.strftime("%Y%m%d")


def main(argv):
    # 인자로 키워드를 주면 그걸로, 없으면 기본 KEYWORDS(차륜/차축/온수통) 사용
    keywords = argv if argv else KEYWORDS
    days = 7  # 최근 일주일 이내

    print("=" * 78)
    print("코레일 전자조달  입찰공고(내자+외자) + 사전공개(물품규격) 키워드 검색")
    print(f"키워드: {', '.join(keywords)}   |   최근 {days}일 이내")
    print("=" * 78)

    try:
        hits = find_bids_by_keywords(keywords, days=days)
        hits += find_specs_by_keywords(keywords, days=days)
    except Exception as e:
        print(f"[오류] {e}")
        return 1

    if not hits:
        print("조건에 맞는 항목이 없습니다.")
        return 0

    # 이미 보낸 항목(고유 id 기준) 제외 → 신규만 추림
    sent = load_sent_log()
    new_hits = [h for h in hits if h["id"] not in sent]

    print(f"매칭: {len(hits)}건  (신규 {len(new_hits)}건 / 기발송 {len(hits) - len(new_hits)}건)\n")
    for i, h in enumerate(hits, 1):
        tag = "신규" if h["id"] not in sent else "기발송"
        print(f"{i:>2}. [{h['source']}/{h['category']}/{tag}] {h['title']}")
        print(f"    {h['meta']}  (매칭:{','.join(h['keywords'])})")
        print(f"    링크: {h['link']}")
        print()

    print("-" * 78)
    if not new_hits:
        print("신규 항목 없음 → 메일을 보내지 않습니다.")
        return 0

    # 메일 발송 (계정정보가 채워져 있을 때만), 신규 항목만 담아서 발송
    subject, text_body, html_body = build_email_bodies(new_hits, keywords, days)
    if GMAIL_USER and GMAIL_APP_PASSWORD and MAIL_TO:
        try:
            sent_to = send_gmail(subject, text_body, html_body)
        except Exception as e:
            print(f"[메일 발송 실패] {e}  (로그 미갱신 → 다음 실행 때 재시도)")
            return 1
        # 발송 성공 후에만 로그에 기록/저장
        mark_sent(sent, new_hits)
        save_sent_log(sent)
        print(f"메일 발송 완료(신규 {len(new_hits)}건) → {', '.join(sent_to)}")
        print(f"발송 로그 갱신: {SENT_LOG}")
        return 0
    else:
        print("메일 미발송: GMAIL_USER / GMAIL_APP_PASSWORD / MAIL_TO 를 채우면 자동 발송됩니다.")
        print("(발송하지 않았으므로 로그도 갱신하지 않습니다.)")

    return 0


if __name__ == "__main__":
    # Windows 콘솔 UTF-8 출력 보정
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(main(sys.argv[1:]))
