"""
毎晩 GitHub Actions で動かすプログラム。
tickers.txt に書いた日本株の 終値・前日比・年間配当・配当利回り・RSI(14日) を取って
data/prices.csv（最新）と data/history.csv（毎日の記録を追記）に保存する。
"""
import csv
import os
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import pandas as pd
import yfinance as yf

JST = timezone(timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))
TICKERS_FILE = os.path.join(HERE, "tickers.txt")
DATA_DIR = os.path.join(HERE, "data")
LATEST_CSV = os.path.join(DATA_DIR, "prices.csv")
HISTORY_CSV = os.path.join(DATA_DIR, "history.csv")
# 株式分割の一覧（エクセルが読み込んで、分割より前の取引の株数・単価を自動で直す）
SPLITS_CSV = os.path.join(DATA_DIR, "splits.csv")
SPLITS_SINCE_YEAR = 2015

COLUMNS = ["取得日", "株価日付", "銘柄コード", "銘柄名", "終値", "前日比%", "年間配当", "配当利回り%", "連続非減配", "RSI14", "状態"]
# history.csv は前からの列のまま（途中で列が増えると表がずれるため、銘柄名・連続非減配は入れない）
HISTORY_COLUMNS = [c for c in COLUMNS if c not in ("銘柄名", "連続非減配")]
# 連続非減配：前の年と比べて「同じか多い」が何年続いているか。この割合までの減りは計算の誤差として同じ扱い
NON_CUT_TOLERANCE = 0.001

# 日本取引所グループ（JPX）が毎月出している「東証上場銘柄一覧」。日本語の銘柄名をここから取る
JPX_LIST_URL = "https://www.jpx.co.jp/markets/statistics-equities/misc/tvdivq0000001vg2-att/data_j.xlsx"


def read_tickers():
    """tickers.txt を読む。# から後ろはメモ扱い（銘柄名の予備にも使う）。数字だけなら .T を付ける。"""
    tickers = []
    memo_names = {}
    with open(TICKERS_FILE, encoding="utf-8") as f:
        for line in f:
            code, _, memo = line.partition("#")
            code = code.strip()
            if not code:
                continue
            if code.isdigit() or (len(code) == 4 and code[:3].isdigit()):
                code = code + ".T"
            if code not in tickers:
                tickers.append(code)
            if memo.strip():
                memo_names[code] = memo.strip()
    return tickers, memo_names


def jpx_names():
    """JPX の上場銘柄一覧から {"7203.T": "トヨタ自動車", ...} を作る。取れなければ空。"""
    try:
        df = pd.read_excel(JPX_LIST_URL, dtype=str)
        names = {}
        for code, name in zip(df["コード"], df["銘柄名"]):
            if isinstance(code, str) and isinstance(name, str):
                # 全角の英数字（ＩＮＰＥＸ など）を半角にそろえる
                names[code.strip() + ".T"] = unicodedata.normalize("NFKC", name).strip()
        print(f"JPX の銘柄名 {len(names)} 件を読み込みました")
        return names
    except Exception as e:
        print(f"JPX の銘柄名を取れませんでした（tickers.txt のメモを使います）: {e}")
        return {}


def rsi_wilder(close: pd.Series, period: int = 14):
    """RSI（ワイルダー方式）。データが足りなければ None。"""
    close = close.dropna()
    if len(close) <= period:
        return None
    diff = close.diff()
    gain = diff.clip(lower=0)
    loss = -diff.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    g, l = avg_gain.iloc[-1], avg_loss.iloc[-1]
    if pd.isna(g) or pd.isna(l):
        return None
    if l == 0:
        return 100.0
    return round(100 - 100 / (1 + g / l), 1)


def non_cut_years(divs: pd.Series, this_year: int):
    """連続非減配の年数。配当（権利落ち日の暦年ごとの合計）が前の年と同じか多い年が、
    去年からさかのぼって何年続いているか。今年はまだ配当が出そろっていないので数えない。
    記録の始まりまで続いていたら「○年以上」（それより前は yfinance に記録がない）。
    配当の記録がなければ ""。"""
    divs = divs[divs > 0]
    if divs.empty:
        return ""
    by_year = divs.groupby(divs.index.year).sum()
    count = divs.groupby(divs.index.year).count()
    first = int(by_year.index.min())  # 記録が始まった年（途中からの記録かもしれないので比べる相手にしない）
    last = this_year - 1
    if last - 1 <= first:  # 比べられる年がない
        return ""
    years = 0
    y = last
    while y - 1 > first:
        now_, prev = float(by_year.get(y, 0.0)), float(by_year.get(y - 1, 0.0))
        n_now, n_prev = int(count.get(y, 0)), int(count.get(y - 1, 0))
        if now_ > 0 and prev > 0 and n_now != n_prev:
            # 決算月の変更や権利落ち日のずれで、その年だけ配当の回数が違うときは 1回あたりで比べる
            now_, prev = now_ / n_now, prev / n_prev
        if now_ <= 0 or prev <= 0 or now_ < prev * (1 - NON_CUT_TOLERANCE):
            return years
        years += 1
        y -= 1
    return f"{years}年以上"


def dividend_and_splits(ticker: str, this_year: int):
    """過去1年の配当合計（1株あたり。取れなければ None）、連続非減配の年数、株式分割の一覧 [(日付, 倍率), ...]。
    配当と分割は同じ「actions」から1回で取る（相手のサーバーへの問い合わせを増やさない）。"""
    try:
        act = yf.Ticker(ticker).actions
    except Exception:
        return None, "", []
    if act is None or act.empty:
        return 0.0, "", []
    div = None
    streak = ""
    if "Dividends" in act.columns:
        divs = act["Dividends"]
        since = pd.Timestamp.now(tz=act.index.tz) - pd.Timedelta(days=365)
        div = round(float(divs[(divs.index >= since) & (divs > 0)].sum()), 2)
        streak = non_cut_years(divs, this_year)
    else:
        div = 0.0
    splits = []
    if "Stock Splits" in act.columns:
        s = act["Stock Splits"]
        for d, ratio in s[s > 0].items():
            if d.year >= SPLITS_SINCE_YEAR:
                splits.append((d.strftime("%Y-%m-%d"), round(float(ratio), 6)))
    return div, streak, splits


def main():
    tickers, memo_names = read_tickers()
    names = jpx_names()
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    print(f"{len(tickers)} 銘柄を取得します")

    # 株価は100銘柄まとめて一気に取る（速い）
    prices = yf.download(tickers, period="6mo", interval="1d", group_by="ticker",
                         auto_adjust=False, progress=False, threads=True)

    rows = []
    split_rows = []
    for t in tickers:
        row = {c: "" for c in COLUMNS}
        row["取得日"] = now
        row["銘柄コード"] = t
        row["銘柄名"] = names.get(t) or memo_names.get(t, "")
        try:
            close = prices[t]["Close"].dropna() if len(tickers) > 1 else prices["Close"].dropna()
            if close.empty:
                raise ValueError("株価なし")
            last = float(close.iloc[-1])
            row["株価日付"] = close.index[-1].strftime("%Y-%m-%d")
            row["終値"] = round(last, 1)
            if len(close) >= 2:
                prev = float(close.iloc[-2])
                row["前日比%"] = round((last - prev) / prev * 100, 2)
            row["RSI14"] = rsi_wilder(close)
            div, streak, splits = dividend_and_splits(t, datetime.now(JST).year)
            row["連続非減配"] = streak
            for d, ratio in splits:
                split_rows.append({"銘柄コード": t, "分割日": d, "倍率": ratio})
            time.sleep(0.3)  # 相手のサーバーに負担をかけないよう少し待つ
            if div is not None:
                row["年間配当"] = div
                row["配当利回り%"] = round(div / last * 100, 2) if last else ""
            row["状態"] = "OK" if div is not None else "配当取得エラー"
        except Exception as e:
            row["状態"] = f"エラー: {e}"
        rows.append(row)

    os.makedirs(DATA_DIR, exist_ok=True)
    # Excel で文字化けしないよう BOM 付き UTF-8
    with open(LATEST_CSV, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)

    # 株式分割の一覧（毎回作り直す。古い順）
    split_rows.sort(key=lambda r: (r["分割日"], r["銘柄コード"]))
    with open(SPLITS_CSV, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["銘柄コード", "分割日", "倍率"])
        w.writeheader()
        w.writerows(split_rows)
    print(f"株式分割 {len(split_rows)} 件 → data/splits.csv")

    new_file = not os.path.exists(HISTORY_CSV)
    with open(HISTORY_CSV, "a", newline="", encoding="utf-8-sig" if new_file else "utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_COLUMNS, extrasaction="ignore")
        if new_file:
            w.writeheader()
        w.writerows(rows)

    ng = [r["銘柄コード"] for r in rows if r["状態"] != "OK"]
    print(f"完了: OK {len(rows) - len(ng)} 件 / うまく取れなかった {len(ng)} 件 {ng}")


if __name__ == "__main__":
    main()
