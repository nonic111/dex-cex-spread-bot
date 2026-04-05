"""
Live дашборд — aiohttp сервер на localhost:DASHBOARD_PORT.

Маршруты:
  GET /           — HTML страница (авто-обновление каждые 10с)
  GET /api/state  — JSON текущего состояния (спреды, позиции, статистика)

Запускать с флагом --dashboard.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from aiohttp import web

import config

if TYPE_CHECKING:
    from bot.tg_bot import BotContext
    from data.shadow_trader import ShadowTrader
    from analysis.token_stats import TokenStats

logger = logging.getLogger(__name__)

_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta http-equiv="refresh" content="10">
<title>DEX↔CEX Spread Bot</title>
<style>
  body { font-family: monospace; background: #0d1117; color: #c9d1d9; margin: 20px; }
  h1   { color: #58a6ff; }
  h2   { color: #8b949e; font-size: 1em; margin-top: 20px; }
  table { border-collapse: collapse; width: 100%; margin-top: 10px; }
  th, td { border: 1px solid #30363d; padding: 6px 10px; text-align: left; }
  th   { background: #161b22; color: #58a6ff; }
  tr:hover { background: #161b22; }
  .verified   { color: #3fb950; }
  .partial    { color: #e3b341; }
  .false      { color: #f85149; }
  .unverified { color: #8b949e; }
  .profit     { color: #3fb950; }
  .loss       { color: #f85149; }
  .stat       { display: inline-block; margin: 8px 20px 8px 0; }
  .stat-val   { font-size: 1.4em; color: #58a6ff; }
</style>
</head>
<body>
<h1>📊 DEX↔CEX Spread Bot</h1>
<div id="stats"></div>
<h2>Топ спреды</h2>
<table id="spreads">
  <tr><th>Токен</th><th>DEX</th><th>CEX</th><th>CG</th><th>Спред</th><th>Статус</th><th>DEX src</th><th>Vol24h</th></tr>
</table>
<h2>Shadow позиции</h2>
<table id="positions">
  <tr><th>Токен</th><th>Направление</th><th>Вход</th><th>Текущая</th><th>P&L</th><th>Спред при входе</th></tr>
</table>
<script>
async function update() {
  const r = await fetch('/api/state');
  const d = await r.json();

  // Stats
  document.getElementById('stats').innerHTML =
    `<span class="stat">Циклов <span class="stat-val">${d.cycles}</span></span>` +
    `<span class="stat">Алертов <span class="stat-val">${d.alerts_today}</span></span>` +
    `<span class="stat">Verified <span class="stat-val">${d.verified_total}</span></span>` +
    `<span class="stat">Ложных <span class="stat-val">${d.false_total}</span></span>`;

  // Spreads
  let st = '<tr><th>Токен</th><th>DEX</th><th>CEX</th><th>CG</th><th>Спред</th><th>Статус</th><th>DEX src</th><th>Vol24h</th></tr>';
  for (const s of d.spreads) {
    const cls = {verified:'verified',partially_verified:'partial',false_spread:'false'}[s.status]||'unverified';
    st += `<tr><td>${s.symbol}</td><td>$${s.dex.toFixed(4)}</td><td>$${s.cex.toFixed(4)}</td>` +
          `<td>${s.cg ? '$'+s.cg.toFixed(4) : '—'}</td>` +
          `<td class="${cls}">${s.spread.toFixed(1)}%</td>` +
          `<td class="${cls}">${s.status}</td><td>${s.src}</td><td>$${s.vol24h.toLocaleString()}</td></tr>`;
  }
  document.getElementById('spreads').innerHTML = st;

  // Positions
  let pt = '<tr><th>Токен</th><th>Направление</th><th>Вход</th><th>Текущая</th><th>P&L</th><th>Спред при входе</th></tr>';
  for (const p of d.positions) {
    const cls = p.pnl >= 0 ? 'profit' : 'loss';
    const sign = p.pnl >= 0 ? '+' : '';
    pt += `<tr><td>${p.symbol}</td><td>${p.direction}</td><td>$${p.entry.toFixed(4)}</td>` +
          `<td>$${p.current.toFixed(4)}</td>` +
          `<td class="${cls}">${sign}$${p.pnl.toFixed(2)} (${sign}${p.pnl_pct.toFixed(1)}%)</td>` +
          `<td>${p.spread_entry.toFixed(1)}%</td></tr>`;
  }
  document.getElementById('positions').innerHTML = pt || pt + '<tr><td colspan="6">Нет открытых позиций</td></tr>';
}
update();
</script>
</body>
</html>"""


class Dashboard:
    def __init__(
        self,
        ctx:           "BotContext",
        shadow_trader: "ShadowTrader",
        token_stats:   "TokenStats",
    ):
        self._ctx    = ctx
        self._shadow = shadow_trader
        self._stats  = token_stats

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/",          self._handle_index)
        app.router.add_get("/api/state", self._handle_state)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", config.DASHBOARD_PORT)
        await site.start()
        logger.info("[Dashboard] Запущен на http://localhost:%d", config.DASHBOARD_PORT)

        # Держать живым вечно
        import asyncio
        while True:
            await asyncio.sleep(3600)

    async def _handle_index(self, _request: web.Request) -> web.Response:
        return web.Response(text=_HTML, content_type="text/html")

    async def _handle_state(self, _request: web.Request) -> web.Response:
        spreads = []
        for vs in sorted(
            getattr(self._ctx, "current_verified", []),
            key=lambda s: s.spread_pct, reverse=True,
        )[:20]:
            src = vs.dex_chain + ("*" if vs.dex_method == "search" else "")
            spreads.append({
                "symbol":  vs.symbol,
                "dex":     vs.adjusted_dex_price,
                "cex":     vs.best_cex_price,
                "cg":      vs.cg_price,
                "spread":  vs.spread_pct,
                "status":  vs.status,
                "src":     src,
                "vol24h":  round(vs.dex_volume_24h),
            })

        positions = []
        for p in self._shadow.open_positions:
            positions.append({
                "symbol":       p.symbol,
                "direction":    p.direction,
                "entry":        p.entry_price,
                "current":      p.current_price,
                "pnl":          p.pnl_usd,
                "pnl_pct":      p.pnl_pct,
                "spread_entry": p.spread_at_entry,
            })

        summ = self._stats.get_summary()

        state = {
            "cycles":        summ["cycles"],
            "alerts_today":  summ["alerts_today"],
            "verified_total": summ["verified_total"],
            "false_total":   summ["false_total"],
            "spreads":       spreads,
            "positions":     positions,
        }
        return web.Response(
            text=json.dumps(state, ensure_ascii=False),
            content_type="application/json",
        )
