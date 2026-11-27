"""
毎晩 GitHub Actions で動かすプログラム。
tickers.txt に書いた日本株の 終値・前日比・年間配当・配当利回り・RSI(14日) を取って
data/prices.csv（最新）と data/history.csv（毎日の記録を追記）に保存する。
"""
import csv
import os
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import yfinance as yf

JST = timezone(timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))
TICKERS_FILE = os.path.join(HERE, "tickers.txt")
DATA_DIR = os.path.join(HERE, "data")
LATEST_CSV = os.path.join(DATA_DIR, "prices.csv")
HISTORY_CSV = os.path.join(DATA_DIR, "history.csv")

COLUMNS = ["取得日", "株価日付", "銘柄コード", "終値", "前日比%", "年間配当", "配当利回り%", "RSI14", "状態"]


def read_tickers():
    """tickers.txt を読む。# から後ろはメモ扱い。数字だけなら .T を付ける。"""
    tickers = []
    with open(TICKERS_FILE, encoding="utf-8") as f:
        for line in f:
            code = line.split("#")[0].strip()
            if not code:
                continue
            if code.isdigit() or (len(code) == 4 and code[:3].isdigit()):
                code = code + ".T"
            if code not in tickers:
                tickers.append(code)
    return tickers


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


def annual_dividend(ticker: str):
    """過去1年の配当合計（1株あたり）。取れなければ None。"""
    try:
        divs = yf.Ticker(ticker).dividends
        if divs is None or divs.empty:
            return 0.0
        since = pd.Timestamp.now(tz=divs.index.tz) - pd.Timedelta(days=365)
        return round(float(divs[divs.index >= since].sum()), 2)
    except Exception:
        return None


def main():
    tickers = read_tickers()
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    print(f"{len(tickers)} 銘柄を取得します")

    # 株価は100銘柄まとめて一気に取る（速い）
    prices = yf.download(tickers, period="6mo", interval="1d", group_by="ticker",
                         auto_adjust=False, progress=False, threads=True)

    rows = []
    for t in tickers:
        row = {c: "" for c in COLUMNS}
        row["取得日"] = now
        row["銘柄コード"] = t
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
            div = annual_dividend(t)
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

    new_file = not os.path.exists(HISTORY_CSV)
    with open(HISTORY_CSV, "a", newline="", encoding="utf-8-sig" if new_file else "utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        if new_file:
            w.writeheader()
        w.writerows(rows)

    ng = [r["銘柄コード"] for r in rows if r["状態"] != "OK"]
    print(f"完了: OK {len(rows) - len(ng)} 件 / うまく取れなかった {len(ng)} 件 {ng}")


if __name__ == "__main__":
    main()
