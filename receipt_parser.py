"""レシートの読み取り結果（文字）から、商品・値引き・合計・カテゴリを取り出す部品。

Streamlit に依存しません。ocr_core.py の read_text() が返した文字を、そのまま渡してください。

    from receipt_parser import parse_receipt
    r = parse_receipt(text)
    r["items"]       … 商品（値引き後の金額つき）
    r["by_category"] … カテゴリ別の合計
    r["checks"]      … 検算の結果（合計と合うか、税率別の小計と合うか）

対応している書き方（これまでに実物で確認できたもの）:
  A) 商品名と金額が離れて読み取られ、金額の後ろに税区分（T・E）が付く形（コストコ型）
  B) 商品名と金額が同じ行に並ぶ、一般的なレシート（※は実物での確認がまだ少なく、見本が増えるほど正確になります）
"""
import datetime
import re

from ocr_core import find_dates

# ==========================================
# 設定（お店ごとの違いは、ここで調整します）
# ==========================================
# 税区分の記号と税率（コストコ：T=10%、E=8%の軽減税率）
TAX_CODE_RATE = {"T": 10, "E": 8}

# カテゴリの候補（キーワードは、商品名に含まれていたら、そのカテゴリにする。小文字で比較）
CATEGORY_KEYWORDS = [
    ("その他", ["ユーロ", "ドル", "外貨", "両替", "ウォン", "バーツ", "チケット", "商品券", "切手", "ギフト券", "金券",
              "quo", "qu0", "クオカード", "図書カード", "テレカ", "プリペイド"]),
    ("外食", ["モーニング", "ランチ", "ディナー", "定食", "ドリンクバー", "食べ放題", "コース料理"]),
    ("サプリ・市販薬", ["サプリ", "ビタミン", "風邪薬", "胃腸薬", "鎮痛", "目薬", "湿布", "ドリンク剤", "プロテイン"]),
    ("ペット", ["ドッグ", "キャット", "猫砂", "ペットシーツ", "ペット", "犬用", "猫用"]),
    ("家電", ["テレビ", "冷蔵庫", "洗濯機", "掃除機", "エアコン", "電子レンジ", "炊飯器", "ドライヤー", "ヒーター",
              "扇風機", "イヤホン", "モニター", "パソコン", "タブレット", "スマホ", "カメラ", "加湿器", "空気清浄機",
              "コーヒーメーカー", "ケトル", "ホットプレート", "アイロン"]),
    ("日用品", ["ペーパー", "タオル", "ティッシュ", "洗剤", "シャンプー", "リンス", "歯ブラシ", "歯磨", "トイレット",
              "ごみ袋", "ゴミ袋", "電池", "スポンジ", "柔軟剤", "ラップ", "ホイル", "マスク", "ハンドソープ", "石鹸",
              "掃除", "ゴム手袋", "ウェットティッシュ", "洗濯", "袋"]),
    ("食費", ["牛乳", "ぎゅうにゅう", "ギュウニュウ", "キュウニュウ", "ヨーグルト", "オイコス", "ハム", "ベーコン", "ソーセージ",
            "肉", "豚", "鶏", "牛", "魚", "サーモン", "米", "パン", "bagel", "ベーグル", "卵", "野菜", "果物", "チーズ",
            "豆腐", "納豆", "ジュース", "茶", "水", "コーヒー", "弁当", "おにぎり", "惣菜", "メンチ", "冷凍", "飲料",
            "ビール", "酒", "ワイン", "菓子", "チョコ", "ポテト", "ヨーグル", "バナナ", "りんご", "トマト", "パスタ",
            "麺", "カレー", "だし", "醤油", "味噌", "砂糖", "塩", "油"]),
]

# 値引き・クーポンの印（この言葉の行は、商品ではなく、値引きとして扱う：形B用）
DISCOUNT_WORDS = ["値引", "割引", "クーポン", "ポイント利用", "引"]
# 商品として数えない行（形B用）
SKIP_WORDS = ["合計", "小計", "お預り", "お釣", "釣銭", "現金", "クレジット", "消費税", "内税", "外税", "対象",
              "点数", "電話", "TEL", "領収", "登録番号", "レシート", "ありがとう", "お買上", "御買上", "カード",
              "ポイント", "会員", "No.", "NO.", "責", "担当", "様"]

STORE_NAMES = [
    ("COSTCO", "コストコ"), ("コストコ", "コストコ"), ("イオン", "イオン"), ("セブン", "セブン-イレブン"),
    ("ファミリーマート", "ファミリーマート"), ("ローソン", "ローソン"), ("ドン・キホーテ", "ドン・キホーテ"),
    ("ヨドバシ", "ヨドバシカメラ"), ("ビックカメラ", "ビックカメラ"), ("ヤマダ", "ヤマダ電機"),
    ("ケーズデンキ", "ケーズデンキ"), ("ダイソー", "ダイソー"), ("マツモトキヨシ", "マツモトキヨシ"),
    ("ウエルシア", "ウエルシア"), ("スギ薬局", "スギ薬局"), ("ニトリ", "ニトリ"), ("ユニクロ", "ユニクロ"),
    ("西友", "西友"), ("ライフ", "ライフ"), ("まいばすけっと", "まいばすけっと"), ("オーケー", "OK"),
]


# ==========================================
# 下ごしらえ
# ==========================================
def _clean(text):
    """読み取りの癖を直す：桁区切りが「.」になったもの（2.698→2,698）、記号のゴミを消す"""
    t = re.sub(r"(?<=\d)\.(?=\d{3}(?!\d))", ",", text)
    t = re.sub(r"[⚫●•◦○°]", " ", t)
    return t


def _num(s):
    return int(s.replace(",", ""))


def _first_number(s):
    m = re.search(r"\d{1,3}(?:,\d{3})+|\d+", s)
    return _num(m.group()) if m else None


def _amount_after(lines, i, key):
    """key のある行（lines[i]）のあとの金額を探す。同じ行になければ、次の行。"""
    tail = lines[i].split(key, 1)[1]
    n = _first_number(tail)
    if n is None and i + 1 < len(lines):
        n = _first_number(lines[i + 1])
    return n


def _is_header_line(s):
    """店名の住所・電話・日付・時刻・番号など、商品ではない行"""
    if re.search(r"\d{4}\s*[年/.\-]\s*\d{1,2}\s*[月/.\-]|\d{1,2}\s*:\s*\d{2}|\d{1,2}\s*時\s*\d{1,2}\s*分|\b0\d{1,3}-\d{2,4}-\d{3,4}\b", s):
        return True
    if re.search(r"https?://|www\.", s):
        return True
    if re.search(r"TEL|領収|登録番号|発行|担当|名\s*称|No\.|NO\.", s):
        return True
    if re.search(r"[都道府県市区町村郡]", s) and re.search(r"\d+-\d+", s):
        return True
    return False


def _is_noise(s):
    """商品名ではない行（数字・記号だけ、商品コードなど）"""
    return len(re.findall(r"[ぁ-んァ-ン一-龥A-Za-z]", s)) < 2


# ==========================================
# カテゴリ
# ==========================================
# 外食のお店（店名に含まれていたら、外食とみなす）
DINING_STORES = ["千疋屋", "スターバックス", "ドトール", "タリーズ", "マクドナルド", "ガスト", "サイゼリヤ", "吉野家", "すき家",
                 "松屋", "コメダ", "モスバーガー", "ケンタッキー", "ミスタードーナツ", "ロイヤルホスト", "くら寿司", "スシロー"]


def _dining_hint(text, store=""):
    """レストラン・フードコートなど、外食のレシートらしいか（「FOOD COURT」「1人」の行、外食のお店の名前）"""
    if re.search(r"FOOD\s*COURT|フードコート|^\s*\d+\s*人\s*$", text, re.I | re.M):
        return True
    return any(w in (store or "") or w in text[:400] for w in DINING_STORES)


def suggest_category(name, rate=None, dictionary=None, dining=False):
    """商品名と税率から、カテゴリを推測する。
    dictionary は、自分で直した結果を貯めたもの（{商品名の一部: カテゴリ}）。最優先で使う。"""
    low = name.lower()
    for word, cat in (dictionary or {}).items():
        if word and word.lower() in low:
            return cat
    for cat, words in CATEGORY_KEYWORDS:
        if any(w.lower() in low for w in words):
            return "外食" if (dining and cat == "食費") else cat
    if dining:
        return "外食"            # 外食のレシートで、ほかに当てはまるものがなければ外食
    if rate == 8:
        return "食費"           # 軽減税率（8%）は、食品・飲料であることが多い
    return "その他"


# ==========================================
# 形A：商品名と金額が離れて読み取られるレシート（税区分 T / E つき）
# ==========================================
_PRICE_CODE = re.compile(r"^(?P<n1>-)?\s*(?P<amt>\d{1,3}(?:,\d{3})+|\d{1,6})\s*(?P<n2>-)?\s*(?P<code>[TE])$")


def _parse_form_a(region):
    pos, neg, events = [], [], []
    expect_cpn = False
    for s in region:
        s = s.strip()
        if not s:
            continue
        m = _PRICE_CODE.match(s)
        if m:
            tup = (_num(m.group("amt")), m.group("code"))
            (neg if (m.group("n1") or m.group("n2")) else pos).append(tup)
            continue
        if s.upper() == "CPN":
            expect_cpn = True
            continue
        if _is_noise(s):
            continue
        events.append(("cpn" if expect_cpn else "item", s))
        expect_cpn = False

    items, cpn_i, item_i, last = [], 0, 0, None
    warnings = []
    n_items = sum(1 for e in events if e[0] == "item")
    n_cpn = sum(1 for e in events if e[0] == "cpn")
    if n_items != len(pos) or n_cpn != len(neg):
        warnings.append(f"商品名{n_items}件・金額{len(pos)}件、値引き名{n_cpn}件・値引き額{len(neg)}件で、数が合いません。")
    for kind, name in events:
        if kind == "item" and item_i < len(pos):
            amt, code = pos[item_i]
            item_i += 1
            last = {"name": name, "gross": amt, "discount": 0, "code": code, "rate": TAX_CODE_RATE.get(code)}
            items.append(last)
        elif kind == "cpn" and cpn_i < len(neg):
            amt, code = neg[cpn_i]
            cpn_i += 1
            if last is not None:
                last["discount"] += amt                       # 値引きは、直前の商品にかける
                last.setdefault("coupons", []).append(name)
    return items, warnings


# ==========================================
# 形B：商品名と金額が同じ行に並ぶレシート（位置から組み立てた行も、これで読む）
# ==========================================
_AMT = r"(?P<amt>\d{1,3}(?:,\d{3})+|\d{1,6})"
_LINE_B = re.compile(
    r"^(?P<name>.*?[ぁ-んァ-ン一-龥A-Za-z].*?)(?:\s*[¥￥]\s*|\s+|(?<=[ぁ-んァ-ン一-龥]))(?P<neg1>[-▲△])?\s*" + _AMT +
    r"\s*(?P<neg2>-)?\s*(?P<mark>※|\*|軽|T|E)?\s*$"
)
_TRAIL = re.compile(r"^(?:[\d,.@¥￥*※×x#\-]+|\d+(?:枚|点|回))$")
_LEAD = re.compile(r"^\d[\d\-]{5,}$")


def _clean_name(name):
    """商品名の後ろにくっついた、商品コード・数量・単価（1768085、1、@3679 など）を取り除く"""
    toks = re.sub(r"\s+", " ", name).strip(" ¥￥").split(" ")
    while len(toks) > 1 and _TRAIL.match(toks[-1]):
        toks.pop()
    while len(toks) > 1 and _LEAD.match(toks[0]):        # 先頭の商品コード（928-9532-095 など）
        toks.pop(0)
    out = " ".join(toks)
    out = re.sub(r"\[非\]|\(売\)|\(買\)", "", out).strip()
    return out


def _real_letters(name):
    return len(re.findall(r"[ぁ-んァ-ン一-龥A-Za-z]", re.sub(r"\d+\s*(?:枚|点|回)", "", name)))


def _parse_form_b(region):
    items, warnings, last, pending = [], [], None, None
    for s in region:
        s = s.strip()
        if not s or _is_header_line(s):
            continue
        m = _LINE_B.match(s)
        if not m:
            # 金額のない行：商品名かもしれないので覚えておく（次の行に金額が来る型）
            if not _is_noise(s) and not any(w in s for w in SKIP_WORDS):
                pending = _clean_name(s)
            continue
        raw = m.group("name")
        if any(w in raw for w in SKIP_WORDS) and not raw.upper().startswith("CPN"):
            continue
        amt = _num(m.group("amt"))
        mark = m.group("mark")
        name = _clean_name(re.sub(r"^CPN\s*", "", raw, flags=re.I))
        is_cpn = raw.upper().startswith("CPN")
        is_discount = is_cpn or bool(m.group("neg1") or m.group("neg2")) or any(w in raw for w in DISCOUNT_WORDS)
        if is_discount:
            if last is not None:
                last["discount"] += amt                       # 値引きは、直前の商品にかける
                last.setdefault("coupons", []).append(name)
            continue
        if _real_letters(name) < 2:                          # 「1枚 @3679」のように商品名が無い行：直前の名前を使う
            if pending is None:
                continue
            name = pending
        pending = None
        rate = TAX_CODE_RATE.get(mark) if mark in ("T", "E") else (8 if mark in ("※", "軽") else None)
        code = "非" if re.search(r"\[非\]|非課税", raw) else (mark or "")
        last = {"name": name, "gross": amt, "discount": 0, "code": code, "rate": rate}
        items.append(last)
    return items, warnings


# ==========================================
# 全体
# ==========================================
def _find_store(lines):
    for l in lines:
        m = re.search(r"(?:売場名|店名)\s*[:：]\s*(\S+)", l)
        if m:
            return m.group(1)
    joined = "\n".join(lines[:15])
    for key, label in STORE_NAMES:
        if key.lower() in joined.lower():
            return label
    for s in lines[:6]:
        if not _is_noise(s):
            return s.strip()
    return ""


def _find_date(text, store):
    """日付を拾う。「10/03/2026」のような月/日/年は、コストコなら 月/日/年、そうでなければ 日付として判断できる向きで読む。"""
    dates = [d for d in find_dates(text)]
    alt = None
    for m, d, y in re.findall(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b", text):
        m, d, y = int(m), int(d), int(y)
        try:
            if m > 12:                                   # 日/月/年 でしか読めない
                dates.append(datetime.date(y, d, m))
            elif store == "コストコ" or d > 12:         # 月/日/年
                dates.append(datetime.date(y, m, d))
            else:                                        # どちらにも読める：月/日/年を採用し、もう一方を控える
                dates.append(datetime.date(y, m, d))
                alt = datetime.date(y, d, m)
        except ValueError:
            pass
    today = datetime.date.today()
    valid = [d for d in dates if d <= today]
    return (valid[0] if valid else None), (alt if alt and alt <= today else None)


def _find_payment(text):
    if re.search(r"クレジット|VISA|MASTER|JCB|AMEX", text, re.I):
        return "カード"
    if re.search(r"PayPay|d払い|楽天ペイ|au ?PAY|メルペイ|QR|バーコード決済", text, re.I):
        return "QR"
    if re.search(r"Suica|PASMO|nanaco|WAON|QUICPay|iD|交通系|電子マネー", text, re.I):
        return "電子マネー"
    if re.search(r"商品券|ギフト券|図書券", text):
        return "商品券"
    if re.search(r"現金|お預か?り|お釣", text):
        return "現金"
    return ""


def _tax_subtotals(lines):
    """「8%対象 4,541」「10%対象 2,158」のような、税率別の小計"""
    out = {}
    for i, s in enumerate(lines):
        m = re.search(r"(8|10)\s*%\s*対象", s)
        if m:
            n = _first_number(s[m.end():])
            if n is None and i + 1 < len(lines):
                n = _first_number(lines[i + 1])
            if n is not None and int(m.group(1)) not in out:
                out[int(m.group(1))] = n
    return out


def _find_total(lines):
    """合計を探す。金額が数行あとに離れて読み取られる場合は、「¥」つきの金額を優先する。"""
    for i, l in enumerate(lines):
        if re.search(r"合計", l) and not re.search(r"小計|税|対象|商品合計", l):
            tail = l.split("合計", 1)[1]
            m = re.search(r"[¥￥]\s*(\d[\d,]*)", tail)
            if m:
                return _num(m.group(1))
            for nxt in lines[i + 1:i + 10]:
                if re.search(r"登録番号", nxt):
                    break
                m = re.search(r"[¥￥]\s*(\d[\d,]*)", nxt)
                if m:
                    return _num(m.group(1))
            n = _first_number(tail)
            if n is None and i + 1 < len(lines):
                n = _first_number(lines[i + 1])
            if n:
                return n
    for i, l in enumerate(lines):
        if "領収金額" in l:
            n = _amount_after(lines, i, "領収金額")
            if n:
                return n
    # どこにも「合計」の金額が見つからないとき：何回も出てくる金額（小計・合計・税率別の対象に同じ額が並ぶ）を合計とみなす
    counts = {}
    for l in lines:
        if _is_header_line(l) or re.search(r"お預|お釣|釣銭|消費税|税等|%", l):
            continue
        for m in re.finditer(r"\d{1,3}(?:,\d{3})+|\d{3,6}", l):
            v = _num(m.group())
            counts[v] = counts.get(v, 0) + 1
    if counts:
        v, c = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
        if c >= 3:
            return v
    return None


def _analyze(text, dictionary=None):
    text = _clean(text)
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    store = _find_store(lines)

    # 商品の範囲：「売上」の次の行から、「合計」の行の手前まで
    start = next((i + 1 for i, l in enumerate(lines) if l.strip("* ") in ("売上", "ご購入明細")), 0)
    end = next((i for i, l in enumerate(lines) if i >= start and re.search(r"合計|小計", l)), len(lines))
    region = lines[start:end]
    total = _find_total(lines)

    dining = _dining_hint(text, store)
    n_codes = sum(1 for l in region if _PRICE_CODE.match(l))
    if n_codes >= 2:
        items, warnings = _parse_form_a(region)
        form = "A"
    else:
        items, warnings = _parse_form_b(region)
        form = "B"

    if not items and total:
        # 商品を拾えなかったとき：商品名らしい最後の行に、合計を当てて1行にする
        names = [_clean_name(l) for l in region
                 if not _is_header_line(l) and not _is_noise(l) and not any(w in l for w in SKIP_WORDS)]
        names = [n for n in names if n and n != store]
        if names:
            items = [{"name": names[-1], "gross": total, "discount": 0,
                      "code": "非" if re.search(r"\[非\]|非課税", text) else "", "rate": None}]
            warnings.append("商品の金額を拾えなかったので、合計を1行にしました。")

    for it in items:
        it["net"] = it["gross"] - it["discount"]
        it["category"] = suggest_category(it["name"], it.get("rate"), dictionary, dining)

    by_cat, by_rate = {}, {}
    for it in items:
        by_cat[it["category"]] = by_cat.get(it["category"], 0) + it["net"]
        if it.get("rate"):
            by_rate[it["rate"]] = by_rate.get(it["rate"], 0) + it["net"]

    items_sum = sum(it["net"] for it in items)
    checks = {"合計": total, "商品の合計": items_sum, "合計と一致": (total is not None and total == items_sum)}
    tax_sub = _tax_subtotals(lines)
    if tax_sub and by_rate:
        checks["税率別の小計と一致"] = all(by_rate.get(r) == v for r, v in tax_sub.items())
        checks["税率別の小計（レシート）"] = tax_sub
    date, date_alt = _find_date(text, store)
    return {
        "store": store, "date": date, "date_alt": date_alt, "payment": _find_payment(text),
        "total": total, "items": items, "by_category": by_cat, "by_rate": by_rate,
        "checks": checks, "warnings": warnings, "form": form,
    }


def parse_receipt(text, dictionary=None, lines_text=None):
    """レシートの文字を解析して、辞書で返す。
    text       … Vision が読み取った順の文字
    lines_text … 単語の位置から組み立て直した行の文字（あれば、両方を試して、合計と合うほうを採用する）"""
    cands = []
    if lines_text:
        r = _analyze(lines_text, dictionary)
        r["source"] = "位置から組み立てた行"
        cands.append(r)
    r = _analyze(text, dictionary)
    r["source"] = "読み取った順"
    cands.append(r)
    good = [c for c in cands if c["items"] and c["checks"]["合計と一致"]]
    if good:
        return good[0]
    return max(cands, key=lambda c: len(c["items"]))
