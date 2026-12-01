"""医療費アプリ → 家計簿アプリへ、月の合計を1行だけ反映する部品。

使い方（医療費アプリ側）:
    from kakeibo_sync import monthly_totals, sync_month_to_kakeibo

    total, card = monthly_totals(df_medical, "2026-11")
    sync_month_to_kakeibo("2026-11", total, card)

必要な設定（医療費アプリの Secrets）:
    [gspread]
    json_secrets = '...'          # 家計簿と同じサービスアカウントでOK
    KAKEIBO_SPREADSHEET_ID = "家計簿のスプレッドシートID"

※ サービスアカウントが家計簿のスプレッドシートの「編集者」になっている必要があります
  （家計簿アプリがすでに使っているものなら、そのままで大丈夫です）。
"""
import calendar
import json

import gspread
import pandas as pd
import streamlit as st

KAKEIBO_SHEET = "家計簿"
CATEGORY = "医療費"
STORE_MARK = "医療費アプリ(自動集計)"   # この店名の行を「自動反映の行」とみなします


def monthly_totals(df, ym, qr_as_card=False):
    """医療費アプリの明細dfから、その月の (合計金額, うちカード利用額) を求める。

    df に必要な列: 「日付」「金額」「支払方法」（現金 / カード / QR）
    qr_as_card=True にすると、QR決済もカード利用額に含めます
    （QR決済の支払い元がクレジットカードの場合に使います）。
    """
    d = df.copy()
    d["日付"] = pd.to_datetime(d["日付"], errors="coerce")
    d = d[d["日付"].dt.strftime("%Y-%m") == ym]
    total = int(pd.to_numeric(d["金額"], errors="coerce").fillna(0).sum())
    card_methods = ["カード", "QR"] if qr_as_card else ["カード"]
    card = int(pd.to_numeric(d.loc[d["支払方法"].isin(card_methods), "金額"], errors="coerce").fillna(0).sum())
    return total, card


def _open_kakeibo_sheet():
    creds = json.loads(st.secrets["gspread"]["json_secrets"])
    gc = gspread.service_account_from_dict(creds)
    return gc.open_by_key(st.secrets["KAKEIBO_SPREADSHEET_ID"]).worksheet(KAKEIBO_SHEET)


def sync_month_to_kakeibo(ym, total, card_total):
    """家計簿に「ym月の医療費」を1行だけ作る。すでにあれば上書きする（何度実行しても1か月1行）。

    ym は "2026-11" の形式。戻り値は "追加" または "更新"。
    """
    ws = _open_kakeibo_sheet()
    values = ws.get_all_values()
    header = [str(h).strip() for h in values[0]]
    year, month = (int(x) for x in ym.split("-"))
    last_day = calendar.monthrange(year, month)[1]

    record = {
        "日付": f"{year:04d}-{month:02d}-{last_day:02d}",
        "カテゴリ": CATEGORY,
        "店名": STORE_MARK,
        "金額": int(total),
        "カード利用額": int(card_total),
        "入力者": "",
        "購入場所": "実店舗",
        "メモ": f"医療費アプリから自動反映（{ym}）",
        "品名": "",
    }
    row = [record.get(h, "") for h in header]   # 家計簿の列順にそろえる

    # 同じ月の自動反映の行を探す
    store_i, date_i = header.index("店名"), header.index("日付")
    for n, r in enumerate(values[1:], start=2):
        r = list(r) + [""] * len(header)
        if r[store_i] != STORE_MARK:
            continue
        d = pd.to_datetime(r[date_i], errors="coerce")
        if pd.notna(d) and d.strftime("%Y-%m") == ym:
            ws.update(range_name=f"A{n}", values=[row], value_input_option="RAW")
            return "更新"

    ws.append_row(row, value_input_option="RAW", table_range="A1")
    return "追加"
