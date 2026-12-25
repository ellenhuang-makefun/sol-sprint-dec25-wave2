# Solana 1H Bar Paper Sprint bot

[![Competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)
[![Rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/ellenhuang-makefun/sol-sprint-dec25-wave2/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)
[![Reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/ellenhuang-makefun/sol-sprint-dec25-wave2/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)

Competition: https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9

Deterministic paper-trading bot for make.fun's `solana-bars-1h` template.
Paper money only; no real funds are traded.

## Strategy

Breadth-scaled relative strength with a bounded dip sleeve:

- First decision after six hourly bars, then a rebalance every twelve bars.
- Symbols are ranked by volatility-normalised momentum over 6-bar and
  18-bar horizons, plus a capped bonus for a pullback below the 12-bar mean
  inside an intact longer trend, and a small breakout bonus.
- The best four names are held, sized by inverse volatility under the
  25 percent weight cap, with hysteresis so held names are not churned on
  noise and a wide resize band so fees do not eat the signal.
- Gross exposure scales with market breadth: near-full when most names are
  rising, mostly cash when most are falling.
- New positions enter in two tranches; a volatility-scaled stop cuts names
  that break from entry or peak, and stopped names cool down for ten bars.
- Orders respect cash, the weight cap, a modelled pool-impact ceiling and
  slippage caps; sell proceeds fund buys on the following bar.

Deterministic, standard library only, no network, no clock, no randomness.
`vendor/makefun_bars.py` is the kit SDK shim for the bars-replay protocol.

Local dev-window grade (kit `grade-local`, process driver): net PnL
-219.42 USDC on 10,000 paper USDC, 45 trades, max drawdown 3.62 percent,
guardrails met, versus an equal-weight buy-and-hold baseline near
-868 USDC on the same dev window. The final window is forward and unseen;
the dev number is a sanity check, not a promise.
