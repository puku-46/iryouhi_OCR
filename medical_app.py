import datetime
import hashlib
import hmac
import io
import json
import re
import unicodedata
from pathlib import Path

import pandas as pd
import streamlit as st

from kakeibo_sync import monthly_totals, sync_month_to_kakeibo

st.set_page_config(page_title="医療費アプリ", page_icon="🏥")

# ==========================================
# 設定
# ==========================================
MED_FILE = Path(__file__).parent / "iryohi.csv"      # ローカル実行用（スプレッドシート未設定のとき）
MED_SHEET = "医療明細"
HEADERS = ["日付", "受診者", "医療機関", "金額", "支払方法", "病名", "メモ", "登録日時", "区分"]
KIND_OPTIONS = ["診療", "調剤"]

# 処方（薬1つにつき1行）を入れる、別のシート
RX_FILE = Path(__file__).parent / "shohou.csv"
RX_SHEET = "処方"
RX_HEADERS = ["日付", "受診者", "薬名", "種別", "数量", "日数", "用法", "処方元", "登録日時", "病名"]
RX_KINDS = ["内服", "外用", "頓服", "注射", "その他"]
PAY_METHODS = ["現金", "カード", "QR"]
QR_AS_CARD = False      # QR決済の支払い元がクレジットカードなら True（カード利用額に含める）
CAT_OPTIONS = ["診察", "検査", "処置・手術", "投薬・調剤", "歯科", "入院", "その他"]

# 診療内容を、読み取った文字から自動で推測するためのキーワード
CAT_KEYWORDS = {
    "診察": r"初診|再診|診察|外来",
    "検査": r"検査|X線|Ｘ線|レントゲン|CT|MRI|血液",
    "処置・手術": r"処置|注射|手術|点滴",
    "投薬・調剤": r"調剤|薬剤|処方|薬局",
    "歯科": r"歯科|歯",
    "入院": r"入院",
}
AMOUNT_KEYS = ["窓口負担", "自己負担", "ご請求", "請求額", "請求金額", "領収金額", "領収額", "お支払", "支払額", "合計"]


# ==========================================
# パスワード（Secrets に APP_PASSWORD があるときだけ入力を求める）
# ==========================================
@st.cache_resource
def _login_failures():
    return []


def check_password():
    try:
        password = st.secrets.get("APP_PASSWORD")
    except Exception:
        password = None
    if not password:
        return True
    if st.session_state.get("authed"):
        return True
    now = datetime.datetime.now().timestamp()
    fails = _login_failures()
    fails[:] = [t for t in fails if now - t < 600]
    if len(fails) >= 10:
        st.error("パスワードの入力失敗が続いたため、しばらく入力できません。10分ほど待ってからお試しください。")
        return False
    entered = st.text_input("パスワード", type="password")
    if entered:
        if hmac.compare_digest(entered.encode("utf-8"), str(password).encode("utf-8")):
            st.session_state["authed"] = True
            st.rerun()
        else:
            fails.append(now)
            st.error("パスワードが違います。")
    return False


# ==========================================
# 保存先（医療費専用のスプレッドシート / ローカルCSV）
# ==========================================
def use_sheets():
    try:
        return "gspread" in st.secrets and "MEDICAL_SPREADSHEET_ID" in st.secrets
    except Exception:
        return False


@st.cache_resource
def get_sheet(name, headers):
    import gspread

    creds = json.loads(st.secrets["gspread"]["json_secrets"])
    gc = gspread.service_account_from_dict(creds)
    sh = gc.open_by_key(st.secrets["MEDICAL_SPREADSHEET_ID"])
    try:
        ws = sh.worksheet(name)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=name, rows=1000, cols=max(10, len(headers)))
    vals = ws.get_all_values()
    if not vals:
        ws.update(range_name="A1", values=[list(headers)])
    else:
        first = [str(h).strip() for h in vals[0]]
        if first[: len(headers)] != list(headers):
            if first and first[0] == headers[0]:
                ws.update(range_name="A1", values=[list(headers)])     # 古い形式の見出し：新しい列を足す
            else:
                ws.insert_row(list(headers), 1)                         # 見出し行が無い：先頭に挿入
    return ws


def get_ws():
    return get_sheet(MED_SHEET, tuple(HEADERS))


def normalize(df):
    df = df.loc[:, ~df.columns.duplicated()]      # 見出しが重複していても、最初の列だけを使う
    df = df.reindex(columns=HEADERS).copy()
    df["日付"] = pd.to_datetime(df["日付"], errors="coerce")
    df = df.dropna(subset=["日付"])
    df["金額"] = pd.to_numeric(df["金額"], errors="coerce").fillna(0).astype(int)
    for c in HEADERS:
        if c not in ("日付", "金額"):
            df[c] = df[c].fillna("").astype(str)
    return df.reset_index(drop=True)


def read_fresh():
    if use_sheets():
        vals = get_ws().get_all_values()
        if len(vals) < 2:
            return normalize(pd.DataFrame(columns=HEADERS))
        header = [str(h).strip() for h in vals[0]]
        body = [(list(r) + [""] * len(header))[: len(header)] for r in vals[1:]]
        return normalize(pd.DataFrame(body, columns=header))
    if not MED_FILE.exists():
        return normalize(pd.DataFrame(columns=HEADERS))
    return normalize(pd.read_csv(MED_FILE, encoding="utf_8_sig", dtype=str, keep_default_na=False))


@st.cache_data(ttl=20, show_spinner=False)
def load_data():
    return read_fresh()


def write_all(df):
    out = df.reindex(columns=HEADERS).copy()
    out["日付"] = pd.to_datetime(out["日付"]).dt.strftime("%Y-%m-%d")
    if use_sheets():
        ws = get_ws()
        ws.clear()
        o = out.astype(object).where(out.notna(), "")
        ws.update(range_name="A1", values=[list(HEADERS)] + o.values.tolist())
    else:
        out.to_csv(MED_FILE, index=False, encoding="utf_8_sig")
    st.cache_data.clear()


def append_row(record):
    if use_sheets():
        get_ws().append_row([record[c] for c in HEADERS], value_input_option="RAW", table_range="A1")
        st.cache_data.clear()
    else:
        df = read_fresh()
        df["日付"] = df["日付"].dt.strftime("%Y-%m-%d")
        df = pd.concat([df, pd.DataFrame([record])], ignore_index=True)
        write_all(normalize(df))


def normalize_rx(df):
    df = df.loc[:, ~df.columns.duplicated()]
    df = df.reindex(columns=RX_HEADERS).copy()
    df["日付"] = pd.to_datetime(df["日付"], errors="coerce")
    df = df.dropna(subset=["日付"])
    df["日数"] = pd.to_numeric(df["日数"], errors="coerce").fillna(0).astype(int)
    for c in RX_HEADERS:
        if c not in ("日付", "日数"):
            df[c] = df[c].fillna("").astype(str)
    return df.reset_index(drop=True)


def read_rx_fresh():
    if use_sheets():
        vals = get_sheet(RX_SHEET, tuple(RX_HEADERS)).get_all_values()
        if len(vals) < 2:
            return normalize_rx(pd.DataFrame(columns=RX_HEADERS))
        header = [str(h).strip() for h in vals[0]]
        body = [(list(r) + [""] * len(header))[: len(header)] for r in vals[1:]]
        return normalize_rx(pd.DataFrame(body, columns=header))
    if not RX_FILE.exists():
        return normalize_rx(pd.DataFrame(columns=RX_HEADERS))
    return normalize_rx(pd.read_csv(RX_FILE, encoding="utf_8_sig", dtype=str, keep_default_na=False))


@st.cache_data(ttl=20, show_spinner=False)
def load_rx():
    return read_rx_fresh()


def write_rx_all(df):
    out = df.reindex(columns=RX_HEADERS).copy()
    out["日付"] = pd.to_datetime(out["日付"]).dt.strftime("%Y-%m-%d")
    if use_sheets():
        ws = get_sheet(RX_SHEET, tuple(RX_HEADERS))
        ws.clear()
        o = out.astype(object).where(out.notna(), "")
        ws.update(range_name="A1", values=[list(RX_HEADERS)] + o.values.tolist())
    else:
        out.to_csv(RX_FILE, index=False, encoding="utf_8_sig")
    st.cache_data.clear()


def append_rx(records):
    if use_sheets():
        get_sheet(RX_SHEET, tuple(RX_HEADERS)).append_rows(
            [[r[c] for c in RX_HEADERS] for r in records], value_input_option="RAW", table_range="A1"
        )
        st.cache_data.clear()
    else:
        df = read_rx_fresh()
        df["日付"] = df["日付"].dt.strftime("%Y-%m-%d")
        df = pd.concat([df, pd.DataFrame(records)], ignore_index=True)
        write_rx_all(normalize_rx(df))


def sync_kakeibo(ym):
    """その月の合計を家計簿に反映する。設定がなければ何もしない。失敗しても医療費の保存は残る。"""
    try:
        if "KAKEIBO_SPREADSHEET_ID" not in st.secrets:
            return None, None
    except Exception:
        return None, None
    try:
        total, card = monthly_totals(read_fresh(), ym, QR_AS_CARD)
        return sync_month_to_kakeibo(ym, total, card), None
    except Exception as e:
        return None, f"家計簿への反映に失敗しました（{type(e).__name__}）。保存自体はできています。"


# ==========================================
# OCR（Tesseract）
# ==========================================
def crop_document(bgr):
    """写真から、領収書（明るくて色のうすい紙）の部分だけを切り出して、まっすぐに補正する。見つからなければ元の画像を返す。"""
    import cv2
    import numpy as np

    h, w = bgr.shape[:2]
    scale = 800 / max(h, w)
    small = cv2.resize(bgr, (int(w * scale), int(h * scale)))
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    sat = cv2.GaussianBlur(hsv[:, :, 1], (9, 9), 0)
    val = cv2.GaussianBlur(hsv[:, :, 2], (9, 9), 0)
    mask = ((sat < 14) & (val > 170)).astype(np.uint8) * 255      # 紙＝色がうすくて明るい
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (25, 25))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, k)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k)
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return bgr
    c = max(cnts, key=cv2.contourArea)
    if cv2.contourArea(c) < 0.12 * small.shape[0] * small.shape[1]:
        return bgr
    box = cv2.boxPoints(cv2.minAreaRect(c)) / scale
    s_ = box.sum(axis=1)
    d_ = np.diff(box, axis=1).ravel()
    pts = np.array(
        [box[np.argmin(s_)], box[np.argmin(d_)], box[np.argmax(s_)], box[np.argmax(d_)]],
        dtype="float32",
    )
    wd = int(max(np.linalg.norm(pts[0] - pts[1]), np.linalg.norm(pts[3] - pts[2])))
    ht = int(max(np.linalg.norm(pts[0] - pts[3]), np.linalg.norm(pts[1] - pts[2])))
    if wd < 300 or ht < 300:
        return bgr
    dst = np.array([[0, 0], [wd - 1, 0], [wd - 1, ht - 1], [0, ht - 1]], dtype="float32")
    return cv2.warpPerspective(bgr, cv2.getPerspectiveTransform(pts, dst), (wd, ht))


def prepare_image(img_bytes, autocrop=True):
    """アップロードされた写真を、読み取り用のPIL画像にする（任意で領収書だけを切り抜く）"""
    from PIL import Image, ImageOps

    if autocrop:
        try:
            import cv2
            import numpy as np

            arr = cv2.imdecode(np.frombuffer(img_bytes, np.uint8), cv2.IMREAD_COLOR)
            if arr is not None:
                arr = crop_document(arr)
                return Image.fromarray(cv2.cvtColor(arr, cv2.COLOR_BGR2RGB))
        except Exception:
            pass                                  # 切り抜きに失敗したら、元の写真をそのまま使う
    return ImageOps.exif_transpose(Image.open(io.BytesIO(img_bytes)))


@st.cache_data(ttl=600, show_spinner="読み取り中…")
def ocr_cached(img_bytes, psm, binarize, autocrop):
    import pytesseract
    from PIL import ImageOps

    try:
        cmd = st.secrets.get("TESSERACT_CMD")
        if cmd:
            pytesseract.pytesseract.tesseract_cmd = cmd
    except Exception:
        pass

    img = prepare_image(img_bytes, autocrop).convert("L")
    w, h = img.size
    longest = max(w, h)
    if longest > 2600:                      # 大きすぎる写真は縮小（速度のため）
        r = 2600 / longest
        img = img.resize((int(w * r), int(h * r)))
    elif longest < 1600:                    # 小さい画像は拡大
        r = 2000 / longest
        img = img.resize((int(w * r), int(h * r)))
    img = ImageOps.autocontrast(img)
    if binarize:
        mean = sum(img.resize((64, 64)).getdata()) / (64 * 64)
        t = mean * 0.85
        img = img.point(lambda p: 255 if p > t else 0)
    try:
        raw = pytesseract.image_to_string(img, lang="jpn+eng", config=f"--psm {psm}")
    except pytesseract.TesseractNotFoundError:
        return "__NOT_FOUND__"
    return raw


def vision_text(img_bytes):
    """Google Cloud Vision（DOCUMENT_TEXT_DETECTION）で文字を読み取る。家計簿と同じサービスアカウントを使う。"""
    import base64

    import requests
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    info = json.loads(st.secrets["gspread"]["json_secrets"])
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    creds.refresh(Request())
    body = {"requests": [{
        "image": {"content": base64.b64encode(img_bytes).decode()},
        "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
        "imageContext": {"languageHints": ["ja"]},
    }]}
    r = requests.post(
        "https://vision.googleapis.com/v1/images:annotate",
        json=body,
        headers={"Authorization": f"Bearer {creds.token}"},
        timeout=60,
    )
    data = r.json()
    if "error" in data:                                   # HTTP全体のエラー（権限・無効など）
        raise RuntimeError(data["error"].get("message", str(data["error"])))
    resp = data["responses"][0]
    if "error" in resp:
        raise RuntimeError(resp["error"].get("message", str(resp["error"])))
    return resp.get("fullTextAnnotation", {}).get("text", "")


def parse_truth(text):
    """「ファイル名,日付,金額」の行から、正解データを作る（ファイル名は拡張子と大文字小文字を無視）"""
    truth = {}
    for line in text.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 3:
            try:
                key = Path(parts[0]).stem.lower()
                truth[key] = (datetime.date.fromisoformat(parts[1]), int("".join(parts[2:])))   # 1,930 のようなカンマ入りも可
            except ValueError:
                pass
    return truth


def _to_jpeg(img, max_side=3000):
    """PIL画像を、読み取りに送る用のJPEG（長辺を max_side 以下に縮小）にする"""
    img = img.convert("RGB")
    longest = max(img.size)
    if longest > max_side:
        r = max_side / longest
        img = img.resize((int(img.size[0] * r), int(img.size[1] * r)))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


@st.cache_data(ttl=600, show_spinner="読み取り中…")
def read_text_cached(img_bytes):
    """Google Vision（元の写真）で読み取る。使えないときは Tesseract に切り替える。（文字, エンジン名）を返す。"""
    try:
        jpg = _to_jpeg(prepare_image(img_bytes, False))
        return normalize_text(vision_text(jpg)), "Google Vision"
    except Exception as e:
        raw = ocr_cached(img_bytes, 6, False, True)
        text = "" if raw == "__NOT_FOUND__" else normalize_text(raw)
        return text, f"Tesseract（Visionが使えませんでした：{type(e).__name__}）"


def normalize_text(t):
    t = unicodedata.normalize("NFKC", t)
    # 日本語OCRは文字の間に空白が入りがちなので、日本語どうしの間の空白は消す
    return re.sub(r"(?<=[^\x00-\x7f])[ \t]+(?=[^\x00-\x7f])", "", t)


def find_dates(text):
    found = []

    def add(y, m, d):
        try:
            found.append(datetime.date(y, m, d))
        except ValueError:
            pass

    for y, m, d in re.findall(r"(?:令和|令|和)\s*(元|\d{1,2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text):
        add(2018 + (1 if y == "元" else int(y)), int(m), int(d))
    for y, m, d in re.findall(r"(20\d{2})\s*[年/\-.]\s*(\d{1,2})\s*[月/\-.]\s*(\d{1,2})", text):
        add(int(y), int(m), int(d))
    for y, m, d in re.findall(r"\bR\s*(\d{1,2})\s*[./]\s*(\d{1,2})\s*[./]\s*(\d{1,2})", text):
        add(2018 + int(y), int(m), int(d))
    return found


# 金額の近くにある言葉（強い＝3点、弱い＝1点）。同じ金額が何回も出てくるほど、確からしいとみなす
STRONG_KEYS = ["領収金額", "領収額", "請求金額", "請求額", "ご請求", "窓口負担", "自己負担", "負担額", "負担金", "お支払", "支払額"]
WEAK_KEYS = ["合計"]


def find_amounts(text):
    num = re.compile(r"(\d{1,3}(?:,\d{3})+|\d{2,7})")
    lines = text.splitlines()
    score, order = {}, []

    def add(s, w):
        v = int(s.replace(",", ""))
        if 10 <= v <= 2_000_000:
            if v not in score:
                score[v] = 0
                order.append(v)
            score[v] += w

    def first_number(s):
        for m in num.finditer(s):
            if s[m.end(): m.end() + 1] not in ("点", "%"):   # 「82点」「10%」は金額ではない
                return m.group(1)
        return None

    for keys, w in ((STRONG_KEYS, 3), (WEAK_KEYS, 1)):
        for key in keys:
            for i, line in enumerate(lines):
                pos = line.find(key)
                if pos < 0:
                    continue
                n = first_number(line[pos + len(key):])           # 言葉の「あとに」ある最初の数字
                if n is None and i + 1 < len(lines):
                    n = first_number(lines[i + 1])
                if n:
                    add(n, w)
    for m in re.finditer(r"¥\s*(\d[\d,]*)|(\d[\d,]*)\s*円", text):   # 円マークのついた数字
        add(m.group(1) or m.group(2), 1)
    ranked = sorted(order, key=lambda v: (-score[v], order.index(v)))
    return ranked[:8]


def find_hospital(text):
    pat = r"病院|医院|クリニック|診療所|薬局|歯科|医療センター|ファーマシー"
    best = ""
    for line in text.splitlines():
        line = line.strip()
        if not re.search(pat, line):
            continue
        line = re.sub(r"^.*?(医療機関名|機関名)\s*[:：。.]?\s*", "", line)   # 「保険医療機関名：」などの見出しを除く
        line = re.sub(r"[\s様]+$", "", line)
        if 2 <= len(line) <= 40:
            if re.search(r"病院|医院|クリニック|診療所|歯科|医療センター", line):
                return line                    # 病院・クリニックの名前を優先
            best = best or line
    return best


def guess_kind(text):
    """調剤（薬局）の書類か、診療（医療機関）の書類かを推測する"""
    return "調剤" if re.search(r"調剤明細書|調剤済|調剤基本料|薬剤料|薬学管理料|薬局", text) else "診療"


RX_UNIT = r"(?:T|錠|カプセル|C|包|瓶|本|g|mL|ml|枚|個|P|袋|セット|管|ボトル|キット|V|A)"


def find_drugs(text):
    """調剤明細書の「調剤」欄から、薬の名前・数量・日数・用法を拾い出す"""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    start = 0
    for i, l in enumerate(lines):
        if l == "調剤":                      # 明細表の区分欄の「調剤」。最後のものを起点にする
            start = i + 1
    head = re.compile(r"^[1-9]\s*(内服|外用|頓服|注射|内用)\s*(\S.*)$")
    drugs, cur = [], None
    for l in lines[start:]:
        if l.startswith("合計"):
            break
        m = head.match(l)
        if m and not re.match(r"(薬剤調製料|薬剤料|調剤)", m.group(2)):
            kind = "内服" if m.group(1) == "内用" else m.group(1)
            cur = {"薬名": m.group(2).strip(), "種別": kind, "数量": "", "日数": 0, "用法": ""}
            drugs.append(cur)
            continue
        if cur is None:
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?\s*" + RX_UNIT, l):
            cur["数量"] = l
        elif re.fullmatch(r"\d+日(?:分)?", l):
            cur["日数"] = int(re.match(r"\d+", l).group())
        else:
            cur["用法"] = (cur["用法"] + " " + l).strip()
    return drugs


def guess_categories(text, hospital):
    cats = [c for c, kw in CAT_KEYWORDS.items() if re.search(kw, text)]
    if "薬局" in hospital and "投薬・調剤" not in cats:
        cats.append("投薬・調剤")
    return cats


# ==========================================
# 画面
# ==========================================
st.title("🏥 医療費アプリ")

if not check_password():
    st.stop()

if use_sheets():
    st.caption("💾 保存先：医療費専用のGoogleスプレッドシート")
else:
    st.caption("💾 保存先：このアプリ内のCSV（テスト用。公開環境では再起動で消えます）")

tab1, tab2, tab3 = st.tabs(["📷 読み取り・登録", "📋 履歴・月合計", "🔬 OCR比較"])

# ---------- タブ1：読み取り・登録 ----------
with tab1:
    flash = st.session_state.pop("flash", None)
    if flash:
        st.success(flash)

    df_med = load_data()
    today = datetime.date.today()
    ver = st.session_state.get("uploader_ver", 0)

    up = st.file_uploader(
        "領収書・明細書の写真（スマホでは「写真を撮る」も選べます）。調剤明細書も一緒に撮ると、薬の名前も読み取ります。",
        type=["jpg", "jpeg", "png"],
        key=f"uploader_{ver}",
    )

    text, dates, amounts, hospital = "", [], [], ""
    kind, drugs = "診療", []
    ks = "manual"
    if up is not None:
        data = up.getvalue()
        ks = hashlib.md5(data).hexdigest()[:10]
        text, engine = read_text_cached(data)
        if text.strip():
            dates = find_dates(text)
            amounts = find_amounts(text)
            hospital = find_hospital(text)
            kind = guess_kind(text)
            drugs = find_drugs(text) if kind == "調剤" else []
        st.image(prepare_image(data, False), caption=f"アップロードした写真（読み取りエンジン：{engine}）")
        with st.expander("読み取った文字（確認用）"):
            st.text(text if text.strip() else "（文字を読み取れませんでした）")
        st.caption("↓ 読み取り結果から自動で入れた内容です。写真と見比べて、違っていたら直してから登録してください。")
    else:
        st.info("写真を選ぶと自動で読み取ります。写真なしで、下の欄に手入力もできます。")

    default_date = next((d for d in dates if d <= today), today)
    past_people = sorted({p for p in df_med["受診者"] if p})

    d_in = st.date_input("診療日・調剤日", default_date, key=f"d_{ks}")
    pc1, pc2 = st.columns(2)
    with pc1:
        picked_person = st.selectbox("受診者", [""] + past_people, key=f"pp_{ks}")
    with pc2:
        new_person = st.text_input("受診者（新しい人はこちらに入力）", key=f"np_{ks}")
    kind_sel = st.radio("区分", KIND_OPTIONS, index=KIND_OPTIONS.index(kind), horizontal=True, key=f"k_{ks}")
    hosp = st.text_input("医療機関（受診先・処方元）", value=hospital, key=f"h_{ks}")
    amt = st.number_input(
        "窓口で支払った金額（円）", min_value=0, step=10,
        value=int(amounts[0]) if amounts else 0, key=f"a_{ks}",
    )
    if len(amounts) > 1:
        st.caption("他の金額の候補： " + " / ".join(f"{a:,}円" for a in amounts[1:]))
    pay = st.radio("支払方法", PAY_METHODS, horizontal=True, key=f"pay_{ks}")
    # 病名・受診の理由：領収証には書かれていないので、自分で入力する（過去に入れたものから選べる）
    past_conds = set()
    for v in df_med["病名"]:
        past_conds.update(x.strip() for x in re.split(r"[、,・]", v) if x.strip())
    for v in load_rx()["病名"]:
        past_conds.update(x.strip() for x in re.split(r"[、,・]", v) if x.strip())
    cond_pick = st.multiselect("病名・受診の理由（過去に入力したものから選べます）", sorted(past_conds), key=f"cp_{ks}")
    cond_new = st.text_input("病名・受診の理由（新しいものはこちらに入力。複数あるときは「、」で区切る）", key=f"cn_{ks}")
    conds = list(dict.fromkeys(cond_pick + [x.strip() for x in re.split(r"[、,]", cond_new) if x.strip()]))
    memo = st.text_input("症状・体調などのメモ（任意）", key=f"m_{ks}")

    rx_df = None
    if kind_sel == "調剤":
        st.markdown("**💊 処方された薬**（読み取り結果です。薬の名前や量は、原本と見比べて、必ず確認してください）")
        cols = ["薬名", "種別", "数量", "日数", "用法", "病名"]
        base = pd.DataFrame(drugs, columns=cols)
        base["日数"] = pd.to_numeric(base["日数"], errors="coerce").fillna(0).astype(int)
        base["病名"] = conds[0] if len(conds) == 1 else ""
        rx_df = st.data_editor(
            base,
            num_rows="dynamic",
            column_config={
                "種別": st.column_config.SelectboxColumn(options=RX_KINDS),
                "日数": st.column_config.NumberColumn(min_value=0, step=1, format="%d"),
                "病名": st.column_config.SelectboxColumn(options=conds) if conds else st.column_config.TextColumn(),
            },
            hide_index=True,
            key=f"rx_{ks}",
        )
        if not drugs:
            st.caption("薬の名前が読み取れませんでした。調剤明細書の写真も撮るか、上の表に直接入力してください（行は表の下の＋で増やせます）。")

    if st.button("登録する", type="primary", key=f"save_{ks}"):
        person = new_person.strip() or picked_person
        if not person:
            st.warning("受診者を選ぶか入力してください。")
        elif amt == 0:
            st.warning("金額が0円です。金額を入力してください。")
        else:
            dup = bool(
                (
                    (df_med["日付"] == pd.Timestamp(d_in))
                    & (df_med["医療機関"] == hosp.strip())
                    & (df_med["金額"] == int(amt))
                ).any()
            )
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            append_row({
                "日付": d_in.strftime("%Y-%m-%d"),
                "受診者": person,
                "医療機関": hosp.strip(),
                "金額": int(amt),
                "支払方法": pay,
                "病名": "、".join(conds),
                "メモ": memo.strip(),
                "登録日時": now,
                "区分": kind_sel,
            })
            n_rx = 0
            if kind_sel == "調剤" and rx_df is not None:
                recs = []
                for _, r in rx_df.iterrows():
                    name = "" if pd.isna(r.get("薬名")) else str(r.get("薬名")).strip()
                    if not name:
                        continue
                    recs.append({
                        "日付": d_in.strftime("%Y-%m-%d"),
                        "受診者": person,
                        "薬名": name,
                        "種別": "" if pd.isna(r.get("種別")) else str(r.get("種別")),
                        "数量": "" if pd.isna(r.get("数量")) else str(r.get("数量")).strip(),
                        "日数": 0 if pd.isna(r.get("日数")) else int(r.get("日数")),
                        "用法": "" if pd.isna(r.get("用法")) else str(r.get("用法")).strip(),
                        "処方元": hosp.strip(),
                        "登録日時": now,
                        "病名": "" if pd.isna(r.get("病名")) else str(r.get("病名")).strip(),
                    })
                if recs:
                    append_rx(recs)
                    n_rx = len(recs)
            ym = d_in.strftime("%Y-%m")
            result, err = sync_kakeibo(ym)
            msg = "登録しました。"
            if n_rx:
                msg += f"処方の薬 {n_rx} 件も記録しました。"
            if result:
                msg += f"家計簿の{ym}の医療費を{result}しました。"
            if err:
                msg += " ⚠️ " + err
            if dup:
                msg += " ⚠️ 同じ日付・医療機関・金額の記録がすでにありました。重複でないか履歴で確認してください。"
            st.session_state["flash"] = msg
            st.session_state["uploader_ver"] = ver + 1     # 写真の選択をリセット
            st.rerun()

# ---------- タブ2：履歴・月合計 ----------
with tab2:
    df_all = load_data()
    if df_all.empty:
        st.info("まだ記録がありません。")
    else:
        df_all = df_all.copy()
        df_all["年月"] = df_all["日付"].dt.strftime("%Y-%m")
        months = sorted(df_all["年月"].unique(), reverse=True)
        sel = st.selectbox("表示する月", months, key="med_month")
        dfm = df_all[df_all["年月"] == sel]

        total, card = monthly_totals(df_all, sel, QR_AS_CARD)
        m1, m2 = st.columns(2)
        m1.metric(f"{sel} の医療費合計", f"{total:,} 円")
        m2.metric("うちカード利用額", f"{card:,} 円")

        st.caption("値はダブルクリックで直せます。削除は「削除」列にチェックを入れて保存してください。")
        view = dfm[HEADERS].copy()
        view["日付"] = view["日付"].dt.strftime("%Y-%m-%d")
        view.insert(0, "削除", False)
        ever = st.session_state.get("med_editor_ver", 0)
        edited = st.data_editor(
            view,
            num_rows="fixed",
            column_config={
                "支払方法": st.column_config.SelectboxColumn(options=PAY_METHODS),
                "登録日時": st.column_config.TextColumn(disabled=True),
            },
            key=f"med_editor_{sel}_{ever}",
        )
        if st.button("変更を確定して保存する", type="primary", key="med_save"):
            keep = normalize(edited[~edited["削除"].fillna(False).astype(bool)].drop(columns="削除"))
            fresh = read_fresh()
            fresh_ym = fresh["日付"].dt.strftime("%Y-%m")
            other = fresh[fresh_ym != sel]
            write_all(pd.concat([other, keep], ignore_index=True))
            touched = {sel} | set(keep["日付"].dt.strftime("%Y-%m"))
            errs = []
            for ym in sorted(touched):
                _, err = sync_kakeibo(ym)
                if err:
                    errs.append(err)
            st.session_state["med_editor_ver"] = ever + 1
            st.session_state["flash_hist"] = "更新しました。" + (" ⚠️ " + errs[0] if errs else "")
            st.rerun()

        fh = st.session_state.pop("flash_hist", None)
        if fh:
            st.success(fh)

        if st.button("この月の合計を家計簿へ反映し直す", key="med_resync"):
            result, err = sync_kakeibo(sel)
            if err:
                st.warning(err)
            elif result:
                st.success(f"家計簿の{sel}の医療費を{result}しました。")
            else:
                st.info("家計簿への連携設定（KAKEIBO_SPREADSHEET_ID）がないため、反映していません。")

        st.divider()
        st.subheader("👤 年間の受診者別集計")
        years = sorted({y[:4] for y in df_all["年月"]}, reverse=True)
        year = st.selectbox("年", years, key="med_year")
        dy = df_all[df_all["年月"].str.startswith(year)]
        st.dataframe(dy.groupby("受診者")["金額"].agg(合計金額="sum", 回数="size"))
        st.caption(f"{year}年の合計: {int(dy['金額'].sum()):,} 円")


    st.divider()
    st.subheader("💊 処方・投薬の履歴")
    rx = load_rx()
    if rx.empty:
        st.info("まだ処方の記録がありません。調剤明細書を撮影して登録すると、ここに履歴が表示されます。")
    else:
        who = st.selectbox("受診者", ["すべて"] + sorted({p for p in rx["受診者"] if p}), key="rx_who")
        rv = rx if who == "すべて" else rx[rx["受診者"] == who]
        rv = rv.copy()
        rv["終了予定"] = rv["日付"] + pd.to_timedelta(rv["日数"], unit="D")
        now_ts = pd.Timestamp(datetime.date.today())

        st.markdown("**いま服用中と思われる薬**（処方日＋日数が、今日以降のもの）")
        cur = rv[(rv["日数"] > 0) & (rv["終了予定"] >= now_ts)].sort_values("終了予定")
        if cur.empty:
            st.caption("該当する薬はありません（日数が入っている内服薬だけが対象です）。")
        else:
            show = cur[["薬名", "数量", "日数", "用法", "病名", "日付", "終了予定"]].copy()
            show["日付"] = show["日付"].dt.strftime("%Y-%m-%d")
            show["終了予定"] = show["終了予定"].dt.strftime("%Y-%m-%d")
            st.dataframe(show, hide_index=True)

        st.markdown("**薬ごとの処方履歴**")
        pick = st.selectbox("薬を選ぶ", ["（すべて）"] + sorted({n for n in rv["薬名"] if n}), key="rx_pick")
        hist = rv if pick == "（すべて）" else rv[rv["薬名"] == pick]
        hist = hist.sort_values("日付", ascending=False)
        show = hist[["日付", "受診者", "薬名", "数量", "日数", "用法", "病名", "処方元"]].copy()
        show["日付"] = show["日付"].dt.strftime("%Y-%m-%d")
        st.dataframe(show, hide_index=True)
        st.caption("※ 薬の名前や量は、読み取りの誤りがありえます。原本（調剤明細書・お薬手帳）を正としてください。")

        st.markdown("**病名ごとの記録**（その病名での受診と、処方された薬）")
        conds_all = set()
        for v in list(df_all["病名"]) + list(rx["病名"]):
            conds_all.update(x.strip() for x in re.split(r"[、,・]", v) if x.strip())
        if not conds_all:
            st.caption("病名が入力された記録がまだありません。登録のときに「病名・受診の理由」を入れると、ここにまとまります。")
        else:
            cpick = st.selectbox("病名を選ぶ", sorted(conds_all), key="cond_pick_hist")
            has = lambda v: cpick in [x.strip() for x in re.split(r"[、,・]", v)]
            visits = df_all[df_all["病名"].apply(has)].sort_values("日付", ascending=False)
            if who != "すべて":
                visits = visits[visits["受診者"] == who]
            v_show = visits[["日付", "受診者", "区分", "医療機関", "メモ"]].copy()
            v_show["日付"] = v_show["日付"].dt.strftime("%Y-%m-%d")
            st.caption("受診・調剤の記録")
            st.dataframe(v_show, hide_index=True)
            drugs_c = rv[rv["病名"].apply(has)].sort_values("日付", ascending=False)
            d_show = drugs_c[["日付", "薬名", "数量", "日数", "用法"]].copy()
            d_show["日付"] = d_show["日付"].dt.strftime("%Y-%m-%d")
            st.caption("この病名で処方された薬")
            st.dataframe(d_show, hide_index=True)

        with st.expander("処方の記録を修正・削除する"):
            edit_view = rx.copy()
            edit_view["日付"] = edit_view["日付"].dt.strftime("%Y-%m-%d")
            edit_view.insert(0, "削除", False)
            rver = st.session_state.get("rx_editor_ver", 0)
            edited_rx = st.data_editor(
                edit_view,
                num_rows="fixed",
                column_config={
                    "種別": st.column_config.SelectboxColumn(options=RX_KINDS),
                    "登録日時": st.column_config.TextColumn(disabled=True),
                },
                key=f"rx_editor_{rver}",
            )
            if st.button("処方の変更を保存する", key="rx_save"):
                keep_rx = normalize_rx(edited_rx[~edited_rx["削除"].fillna(False).astype(bool)].drop(columns="削除"))
                write_rx_all(keep_rx)
                st.session_state["rx_editor_ver"] = rver + 1
                st.session_state["flash_hist"] = "処方の記録を更新しました。"
                st.rerun()

# ---------- タブ3：OCRエンジンの比較 ----------
CMP_ENGINES = (
    ("Tesseract(切り抜き)", "tess"),
    ("Vision(切り抜き)", "v_crop"),
    ("Vision(元の写真)", "v_orig"),
)

with tab3:
    st.subheader("🔬 OCRエンジンの比較")
    st.caption(
        "同じ写真を、Tesseract と Google Cloud Vision で読み取って、結果を並べて比べます。"
        "Vision は、「領収書だけを切り抜いた写真」と「元の写真」の2通りを試すので、"
        "写真1枚につき2回分（毎月1,000回までの無料枠）を使います。"
    )
    cmp_files = st.file_uploader(
        "比較する写真（複数選べます）", type=["jpg", "jpeg", "png"],
        accept_multiple_files=True, key="cmp_files",
    )
    truth_text = st.text_area(
        "正解データ（任意）：「ファイル名,日付,金額」を1行ずつ貼り付けると、自動で採点します",
        height=120, key="cmp_truth", placeholder="IMG_0240.jpeg,2026-07-10,1210",
    )

    if cmp_files and st.button("読み取りを実行", type="primary", key="cmp_run"):
        results = []
        bar = st.progress(0.0)
        for i, f in enumerate(cmp_files):
            data = f.getvalue()
            row = {"name": f.name, "err": []}
            raw = ocr_cached(data, 6, False, True)
            row["tess"] = "" if raw == "__NOT_FOUND__" else normalize_text(raw)
            for key, crop in (("v_crop", True), ("v_orig", False)):
                try:
                    jpg = _to_jpeg(prepare_image(data, crop))
                    row[key] = normalize_text(vision_text(jpg))
                except Exception as e:
                    row[key] = ""
                    row["err"].append(f"{key}: {type(e).__name__}: {e}")
            results.append(row)
            bar.progress((i + 1) / len(cmp_files))
        st.session_state["cmp_results"] = results

    results = st.session_state.get("cmp_results")
    if results:
        truth = parse_truth(truth_text)
        today_d = datetime.date.today()
        table, score = [], {}
        for r in results:
            t = truth.get(Path(r["name"]).stem.lower())
            for eng, key in CMP_ENGINES:
                text = r.get(key, "")
                dates = find_dates(text)
                amts = find_amounts(text)
                d_top = next((d for d in dates if d <= today_d), None)
                a_top = amts[0] if amts else None
                row = {
                    "ファイル": r["name"], "エンジン": eng,
                    "文字数": len(text),
                    "日付(1位)": d_top.isoformat() if d_top else "—",
                    "金額(1位)": f"{a_top:,}" if a_top else "—",
                    "金額の候補": " / ".join(f"{a:,}" for a in amts[:4]) or "—",
                    "医療機関": find_hospital(text) or "—",
                }
                if t:
                    sc = score.setdefault(eng, {"n": 0, "d_top": 0, "a_top": 0, "a_in": 0})
                    sc["n"] += 1
                    sc["d_top"] += int(d_top == t[0])
                    sc["a_top"] += int(a_top == t[1])
                    sc["a_in"] += int(t[1] in amts)
                    row["日付"] = "○" if d_top == t[0] else "×"
                    row["金額(1位)の判定"] = "○" if a_top == t[1] else "×"
                    row["金額が候補内"] = "○" if t[1] in amts else "×"
                table.append(row)
        st.dataframe(pd.DataFrame(table), hide_index=True)
        st.caption("「文字数」は、読み取れた文字の量です。表の一部が丸ごと抜けたときは、この数が大きく減ります。")

        if score:
            st.markdown("**採点の結果**")
            cols = st.columns(len(score))
            for col, (eng, sc) in zip(cols, score.items()):
                col.metric(eng, f"金額(1位) {sc['a_top']}/{sc['n']}", f"日付 {sc['d_top']}/{sc['n']}", delta_color="off")
                col.caption(f"金額が候補の中に入っていた: {sc['a_in']}/{sc['n']}")

        errs = [f"{r['name']}: {e}" for r in results for e in r["err"]]
        if errs:
            st.warning("Google Vision でエラーが出ました。\n\n" + "\n\n".join(errs))

        st.caption("読み取った文字そのものは、下の保存ボタンでテキストファイルにできます（診療内容や氏名が含まれます）。")
        for r in results:
            with st.expander(f"読み取った文字：{r['name']}"):
                full = "\n\n".join(f"[{eng}]\n{r.get(key, '')}" for eng, key in CMP_ENGINES)
                st.download_button(
                    "この読み取り結果をテキストファイルで保存",
                    data=full.encode("utf-8"),
                    file_name=f"ocr_{Path(r['name']).stem}.txt",
                    mime="text/plain",
                    key=f"cmp_dl_{r['name']}",
                )
                c1, c2 = st.columns(2)
                c1.markdown("**Vision(切り抜き)**")
                c1.text(r.get("v_crop") or "（なし）")
                c2.markdown("**Vision(元の写真)**")
                c2.text(r.get("v_orig") or "（なし）")
