"""OCRの共通部品。

医療費アプリ・家計簿アプリ・OCR受付アプリなど、複数のアプリから使い回すためのファイルです。
このファイルは Streamlit に依存しません（Googleの認証情報などは、呼び出す側から渡します）。

主な使い方（アプリ側）:
    from ocr_core import read_text
    text, engine = read_text(写真のバイト列, creds_info=サービスアカウントのJSON(辞書))

含まれるもの:
    prepare_image / crop_document : 写真の下ごしらえ（向きの補正、領収書の切り抜き）
    to_jpeg                       : 読み取りに送るJPEGの作成
    vision_text / vision_annotate : Google Cloud Vision で読み取る（REST、追加の部品は不要）
    rebuild_lines / vision_text_and_lines : 単語の位置から、同じ高さの文字を1行にまとめ直す
    tesseract_text                : Tesseract で読み取る（Visionが使えないときの予備）
    read_text                     : Vision を主役に、だめなら Tesseract に切り替える
    normalize_text / find_dates   : 書類を問わず使える、文字の整形と日付の拾い出し
    mask_sensitive                : 長い番号（会員番号・カード番号）を伏せ字にする
"""
import base64
import datetime
import io
import re
import unicodedata


# ==========================================
# 文字の整形・日付
# ==========================================
def normalize_text(t):
    """全角を半角にそろえ、日本語どうしの間の余分な空白を消す"""
    t = unicodedata.normalize("NFKC", t)
    return re.sub(r"(?<=[^\x00-\x7f])[ \t]+(?=[^\x00-\x7f])", "", t)


def find_dates(text):
    """文章の中から日付（和暦・西暦）を拾い、datetime.date のリストで返す。
    「令和」の「和」が読み取れず「令」だけになったものも拾う。"""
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


def mask_sensitive(text):
    """カード番号・会員番号のような、長い数字の並びを伏せ字にする（テキストを人に送る前などに使う）"""
    t = re.sub(r"\d{4}[- ]\d{4}[- ]\d{4}[- ]\d{3,4}", "●●●●-●●●●-●●●●-●●●●", text)
    return re.sub(r"(?<![\d,.])\d{9,}(?![\d,.])", lambda m: "●" * len(m.group()), t)


# ==========================================
# 写真の下ごしらえ
# ==========================================
def crop_document(bgr):
    """写真から、書類（明るくて色のうすい紙）の部分だけを切り出して、まっすぐに補正する。
    見つからなければ元の画像を返す。
    ※ 影で暗くなった部分を切り落とすことがあるので、Vision には元の写真を送るのがおすすめです。"""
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
    """アップロードされた写真を、読み取り用のPIL画像にする（向きを補正し、任意で書類だけを切り抜く）"""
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


def to_jpeg(img, max_side=3000):
    """PIL画像を、読み取りに送る用のJPEG（長辺を max_side 以下に縮小）にする"""
    img = img.convert("RGB")
    longest = max(img.size)
    if longest > max_side:
        r = max_side / longest
        img = img.resize((int(img.size[0] * r), int(img.size[1] * r)))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


# ==========================================
# 読み取りエンジン
# ==========================================
def vision_annotate(jpeg_bytes, creds_info):
    """Google Cloud Vision（DOCUMENT_TEXT_DETECTION）を呼び出し、応答（辞書）を返す。
    creds_info は、サービスアカウントのJSONを辞書にしたもの。"""
    import requests
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    creds.refresh(Request())
    body = {"requests": [{
        "image": {"content": base64.b64encode(jpeg_bytes).decode()},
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
    return resp


def vision_text(jpeg_bytes, creds_info):
    """Vision で読み取った文字（全文）を返す"""
    return vision_annotate(jpeg_bytes, creds_info).get("fullTextAnnotation", {}).get("text", "")


def rebuild_lines(annotation):
    """Visionの応答（単語の位置つき）から、同じ高さに並んだ単語を1行にまとめた文字を作る。
    表のあるレシートでは、読み取りの順番が「商品名がまとまって先、金額があと」のように、
    ばらばらになることがあります。位置から組み立て直すと、商品名と金額が同じ行に戻ります。
    写真が傾いていても、単語の向きから傾きを求めて補正します。"""
    import math

    words = []
    for page in annotation.get("fullTextAnnotation", {}).get("pages", []):
        for block in page.get("blocks", []):
            for para in block.get("paragraphs", []):
                for w in para.get("words", []):
                    text = "".join(sym.get("text", "") for sym in w.get("symbols", []))
                    v = w.get("boundingBox", {}).get("vertices", [])
                    if not text or len(v) < 4:
                        continue
                    words.append((text, [(p.get("x", 0), p.get("y", 0)) for p in v]))
    if not words:
        return ""

    angs = sorted(math.atan2(p[1][1] - p[0][1], p[1][0] - p[0][0]) for _, p in words)
    th = angs[len(angs) // 2]                              # 文字の並ぶ向き（傾き）
    c, s = math.cos(th), math.sin(th)

    items = []
    for text, p in words:
        cx = sum(x for x, _ in p) / 4
        cy = sum(y for _, y in p) / 4
        x, y = cx * c + cy * s, -cx * s + cy * c           # 傾きを戻した座標
        h = max(abs((p[3][1] - p[0][1]) * c - (p[3][0] - p[0][0]) * s), 1.0)
        w = max(abs((p[1][0] - p[0][0]) * c + (p[1][1] - p[0][1]) * s), 1.0)
        items.append({"t": text, "x": x, "y": y, "h": h, "w": w})

    med_h = sorted(i["h"] for i in items)[len(items) // 2]
    items.sort(key=lambda i: i["y"])
    lines, cur = [], []
    for it in items:
        if cur and abs(it["y"] - sum(i["y"] for i in cur) / len(cur)) > 0.5 * med_h:
            lines.append(cur)
            cur = []
        cur.append(it)
    if cur:
        lines.append(cur)

    out = []
    for ln in lines:
        ln.sort(key=lambda i: i["x"])
        text = ""
        for k, it in enumerate(ln):
            if k:
                gap = (it["x"] - it["w"] / 2) - (ln[k - 1]["x"] + ln[k - 1]["w"] / 2)
                text += " " if gap > 0.35 * med_h else ""
            text += it["t"]
        out.append(text)
    return "\n".join(out)


def vision_text_and_lines(jpeg_bytes, creds_info):
    """Vision を1回だけ呼んで、（読み取った順の文字, 位置から組み立てた行の文字）を返す"""
    ann = vision_annotate(jpeg_bytes, creds_info)
    return ann.get("fullTextAnnotation", {}).get("text", ""), rebuild_lines(ann)


def tesseract_text(img_bytes, psm=6, binarize=False, autocrop=True, tesseract_cmd=None):
    """Tesseract で読み取った文字（そのまま）を返す。Tesseract 本体が無いときは RuntimeError。"""
    import pytesseract
    from PIL import ImageOps

    if tesseract_cmd:
        pytesseract.pytesseract.tesseract_cmd = tesseract_cmd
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
        return pytesseract.image_to_string(img, lang="jpn+eng", config=f"--psm {psm}")
    except pytesseract.TesseractNotFoundError as e:
        raise RuntimeError("Tesseract が見つかりません") from e


def read_text(img_bytes, creds_info=None, tesseract_cmd=None):
    """写真から文字を読み取る。（文字, エンジン名）を返す。
    Vision（元の写真）を主役にし、使えないとき（認証情報なし・エラー）だけ Tesseract に切り替える。"""
    reason = "Vision未設定"
    if creds_info:
        try:
            jpg = to_jpeg(prepare_image(img_bytes, False))
            return normalize_text(vision_text(jpg, creds_info)), "Google Vision"
        except Exception as e:
            reason = f"Visionが使えませんでした：{type(e).__name__}"
    try:
        return normalize_text(tesseract_text(img_bytes, 6, False, True, tesseract_cmd)), f"Tesseract（{reason}）"
    except Exception as e:
        return "", f"読み取り失敗（{reason}／{type(e).__name__}）"
