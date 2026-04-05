#!/usr/bin/env python3
"""
Анализ исторических shadow сделок из logs/shadow_trades.jsonl

Использование:
  python backtest.py                           # полный анализ
  python backtest.py --days 7                  # последние 7 дней
  python backtest.py --file logs/shadow_trades.jsonl
"""

import argparse
import json
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path


# ──────────────────────────────────────────────
# Загрузка
# ──────────────────────────────────────────────

def load_trades(path: str) -> list[dict]:
    trades = []
    p = Path(path)
    if not p.exists():
        print(f"[!] Файл не найден: {path}")
        return []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    trades.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return trades


def filter_by_days(trades: list[dict], days: int) -> list[dict]:
    if days <= 0:
        return trades
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [t for t in trades if t.get("ts", "") >= cutoff]


# ──────────────────────────────────────────────
# Форматирование
# ──────────────────────────────────────────────

def _bar(value: float, max_val: float, width: int = 12) -> str:
    if max_val <= 0:
        return ""
    filled = int(abs(value) / max_val * width)
    char = "█" if value >= 0 else "░"
    return char * min(filled, width)


def _pnl_str(val: float) -> str:
    return f"+${val:.2f}" if val >= 0 else f"-${abs(val):.2f}"


# ──────────────────────────────────────────────
# Анализ
# ──────────────────────────────────────────────

def analyze(trades: list[dict]) -> None:
    opens  = {t["id"]: t for t in trades if t.get("action") == "open" and "id" in t}
    closes = [t for t in trades if t.get("action") == "close"]

    if not closes:
        print("Нет закрытых сделок в выборке.")
        return

    total     = len(closes)
    wins      = [t for t in closes if t.get("net_pnl", 0) > 0]
    losses    = [t for t in closes if t.get("net_pnl", 0) <= 0]
    total_pnl = sum(t.get("net_pnl", 0) for t in closes)
    win_rate  = len(wins) / total * 100 if total else 0
    avg_win   = sum(t["net_pnl"] for t in wins) / len(wins) if wins else 0
    avg_loss  = sum(t["net_pnl"] for t in losses) / len(losses) if losses else 0
    rr        = abs(avg_win / avg_loss) if avg_loss else 0

    total_fees     = sum(t.get("entry_fee", 0) + t.get("exit_fee", 0) for t in closes)
    total_funding  = sum(t.get("funding_cost", 0) for t in closes)
    total_slippage = sum(t.get("slippage_cost", 0) for t in closes)

    sep = "═" * 58

    print(sep)
    print("  АНАЛИЗ SHADOW СДЕЛОК")
    print(sep)
    print(f"  Сделок всего:     {total}  ({len(wins)}W / {len(losses)}L)")
    print(f"  Win rate:         {win_rate:.1f}%")
    print(f"  Общий P&L:        {_pnl_str(total_pnl)}")
    print(f"  Средний Win:      {_pnl_str(avg_win)}")
    print(f"  Средний Loss:     {_pnl_str(avg_loss)}")
    print(f"  Risk/Reward:      {rr:.2f}")
    print(f"  Комиссии итого:   ${total_fees:.3f}")
    print(f"  Funding итого:    ${total_funding:.3f}")
    print(f"  Slippage итого:   ${total_slippage:.3f}")

    # ── По причинам закрытия ──────────────────

    print(f"\n{'─'*58}")
    print("  ПО ПРИЧИНАМ ЗАКРЫТИЯ")
    print(f"{'─'*58}")
    by_reason: dict[str, list] = defaultdict(list)
    for t in closes:
        by_reason[t.get("reason", "unknown")].append(t)

    reason_labels = {
        "take_profit":           "Take Profit",
        "stop_loss":             "Stop Loss",
        "trailing_stop":         "Trailing Stop",
        "spread_converged_loss": "Спред сошёлся (убыток)",
        "timeout":               "Таймаут (4ч)",
        "blacklisted":           "Блоклист",
        "manual":                "Ручное",
    }
    for reason in ["take_profit", "trailing_stop", "spread_converged_loss",
                   "stop_loss", "timeout", "blacklisted", "manual", "unknown"]:
        trades_r = by_reason.get(reason)
        if not trades_r:
            continue
        pnl_r = sum(t.get("net_pnl", 0) for t in trades_r)
        w = sum(1 for t in trades_r if t.get("net_pnl", 0) > 0)
        wr = w / len(trades_r) * 100 if trades_r else 0
        label = reason_labels.get(reason, reason)
        print(f"  {label:<26} {len(trades_r):3d}  P&L {_pnl_str(pnl_r):<10}  WR {wr:.0f}%")

    # ── По токенам ────────────────────────────

    print(f"\n{'─'*58}")
    print("  ПО ТОКЕНАМ (топ 10 по P&L)")
    print(f"{'─'*58}")
    by_sym: dict[str, list] = defaultdict(list)
    for t in closes:
        by_sym[t.get("symbol", "?")].append(t)

    sym_stats = []
    for sym, trades_s in by_sym.items():
        pnl = sum(t.get("net_pnl", 0) for t in trades_s)
        w   = sum(1 for t in trades_s if t.get("net_pnl", 0) > 0)
        sym_stats.append((sym, len(trades_s), w, pnl))
    sym_stats.sort(key=lambda x: x[3], reverse=True)

    max_pnl = max(abs(x[3]) for x in sym_stats) if sym_stats else 1
    for sym, cnt, w, pnl in sym_stats[:10]:
        wr  = w / cnt * 100 if cnt else 0
        bar = _bar(pnl, max_pnl)
        print(f"  {sym:<12} {cnt:3d} сд  {_pnl_str(pnl):<10} WR {wr:.0f}%  {bar}")

    # ── По верификации ────────────────────────

    print(f"\n{'─'*58}")
    print("  ПО ВЕРИФИКАЦИИ (из open лога)")
    print(f"{'─'*58}")
    by_verif: dict[str, list] = defaultdict(list)
    for t in closes:
        trade_id = t.get("id")
        open_rec = opens.get(trade_id)
        verif    = open_rec.get("verification", "unknown") if open_rec else "unknown"
        by_verif[verif].append(t)

    for verif, trades_v in sorted(by_verif.items()):
        pnl = sum(t.get("net_pnl", 0) for t in trades_v)
        w   = sum(1 for t in trades_v if t.get("net_pnl", 0) > 0)
        wr  = w / len(trades_v) * 100 if trades_v else 0
        print(f"  {verif:<22} {len(trades_v):3d} сд  {_pnl_str(pnl):<10}  WR {wr:.0f}%")

    # ── По дням ───────────────────────────────

    print(f"\n{'─'*58}")
    print("  ПО ДНЯМ")
    print(f"{'─'*58}")
    by_day: dict[str, list] = defaultdict(list)
    for t in closes:
        day = t.get("ts", "")[:10]
        if day:
            by_day[day].append(t)

    cumulative = 0.0
    for day in sorted(by_day.keys()):
        trades_d = by_day[day]
        pnl = sum(t.get("net_pnl", 0) for t in trades_d)
        cumulative += pnl
        w   = sum(1 for t in trades_d if t.get("net_pnl", 0) > 0)
        wr  = w / len(trades_d) * 100 if trades_d else 0
        bar = _bar(pnl, 5.0)
        print(f"  {day}  {len(trades_d):3d} сд  {_pnl_str(pnl):<10}  WR {wr:.0f}%  "
              f"cumul {_pnl_str(cumulative):<10} {bar}")

    # ── По часам UTC ──────────────────────────

    print(f"\n{'─'*58}")
    print("  ПО ЧАСАМ UTC (лучшее время)")
    print(f"{'─'*58}")
    by_hour: dict[int, list] = defaultdict(list)
    for t in closes:
        ts = t.get("ts", "")
        if len(ts) >= 13:
            try:
                by_hour[int(ts[11:13])].append(t)
            except ValueError:
                pass

    hour_stats = []
    for hour, trades_h in by_hour.items():
        pnl = sum(t.get("net_pnl", 0) for t in trades_h)
        w   = sum(1 for t in trades_h if t.get("net_pnl", 0) > 0)
        hour_stats.append((hour, len(trades_h), w, pnl))
    hour_stats.sort(key=lambda x: x[3], reverse=True)

    max_h = max(abs(x[3]) for x in hour_stats) if hour_stats else 1
    for hour, cnt, w, pnl in hour_stats:
        wr  = w / cnt * 100 if cnt else 0
        bar = _bar(pnl, max_h)
        print(f"  {hour:02d}:00  {cnt:3d} сд  {_pnl_str(pnl):<10}  WR {wr:.0f}%  {bar}")

    # ── По цепочкам DEX ───────────────────────

    print(f"\n{'─'*58}")
    print("  ПО ЦЕПОЧКАМ DEX (из open лога)")
    print(f"{'─'*58}")
    by_chain: dict[str, list] = defaultdict(list)
    for t in closes:
        open_rec = opens.get(t.get("id", ""))
        chain    = open_rec.get("dex_chain", "unknown") if open_rec else "unknown"
        by_chain[chain].append(t)

    for chain, trades_c in sorted(by_chain.items()):
        pnl = sum(t.get("net_pnl", 0) for t in trades_c)
        w   = sum(1 for t in trades_c if t.get("net_pnl", 0) > 0)
        wr  = w / len(trades_c) * 100 if trades_c else 0
        print(f"  {chain:<16} {len(trades_c):3d} сд  {_pnl_str(pnl):<10}  WR {wr:.0f}%")

    print(sep)


# ──────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Анализ shadow сделок")
    parser.add_argument("--file", default="logs/shadow_trades.jsonl",
                        help="Путь к JSONL файлу (default: logs/shadow_trades.jsonl)")
    parser.add_argument("--days", type=int, default=0,
                        help="Анализировать только последние N дней (0 = все)")
    args = parser.parse_args()

    trades = load_trades(args.file)
    if not trades:
        return

    trades = filter_by_days(trades, args.days)
    period = f"последние {args.days} дн." if args.days > 0 else "весь период"
    print(f"Загружено {len(trades)} записей из '{args.file}' ({period})\n")

    analyze(trades)


if __name__ == "__main__":
    main()
