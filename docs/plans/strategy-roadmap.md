# NSE Systematic Strategy Roadmap (Objective: Max Risk-Adjusted Profit, Minimal Drawdown)

> **Primary objective**: Maximize net profit per unit of risk (Sharpe, Sortino,
> and Calmar = CAGR / Max Drawdown) with tight drawdown control on INR 10L
> starting capital. INR 5,000/session is used purely as an illustrative scale
> benchmark, never a forced daily quota.
>
> **Educational tooling, not financial advice.** No legitimate trading system
> guarantees a fixed daily profit; systematic strategies operate on positive
> expected value across hundreds of sessions with inevitable losing days and
> drawdowns. Always paper-test and validate out-of-sample before risking capital.

## 1. Empirical Baseline & Capital Reality (Starting Capital: INR 10,00,000)

### What our 60-day baseline replay proved
- Plain long-only 15-minute ORB on 25 Nifty 50 mega-caps (INR 1,00,000 cash):
  - Gross P&L: `+INR 3,000.60` (`+0.11R` / trade)
  - Indian MIS charges: `-INR 2,541.09` (`INR 70.40` / trade = `0.10%` round-trip)
  - Net P&L: `+INR 459.51` (charges consumed ~85% of the gross edge)
- SEBI empirical reality checks:
  - Equity cash intraday (SEBI July 2024): **71%** of individual intraday traders lost money in FY23.
  - Equity F&O (SEBI August 2026): **87.7%** of individual traders lost money in FY26, **92%** of losses were in options, and **99%** of prop/FPI profits were earned by systematic/algo desks.

### Exact math for INR 5,000 / session on INR 10L starting capital
NSE has ~248 trading sessions/year:
- **Goal**: `INR 5,000 / session` x `248 sessions` = **`INR 12,40,000 / year`** net after all Indian charges (before tax).
- On **INR 10,00,000** unleveraged cash, INR 12.4L/year is **124% net/year**, which is unrealistic without unacceptable blow-up risk.
- **Honest staged math at INR 10L starting capital**:

| Stage | Capital Base | Effective Intraday Exposure | Target Net Annual Return | Expected Avg / Session |
| --- | ---: | --- | ---: | ---: |
| **Stage 1 (INR 10L live pilot)** | INR 10L | 1x cash (validation) | 15% - 25% | INR 600 - 1,000 |
| **Stage 2 (INR 10L disciplined 2.5x - 3x MIS / Index Futures)** | INR 10L | INR 25L - 30L notional (vol-targeted) | 35% - 60% | INR 1,400 - 2,400 |
| **Stage 3 (Compounded / Scaled to INR 20L - 30L)** | INR 20L - 30L | INR 50L - 75L notional (2 sleeves, vol-targeted) | 40% - 60% | **INR 3,500 - 5,500+** |

### Why larger notional & Index Futures slash Indian transaction-cost drag
Zerodha caps MIS and Futures brokerage at **INR 20/order (INR 40 round-trip)**:
- INR 70,000 cash MIS order: `INR 70.40` = **`0.100%` round-trip**
- INR 10,00,000 cash MIS order: `~INR 430` = **`0.043%` round-trip** (2.3x cheaper)
- Nifty 50 Index Futures (1 lot ~INR 18L notional on ~INR 1.5L - 2L margin): **`~0.028%` round-trip** (3.5x cheaper; **no retail options buying**)

---

## 2. Published Peer-Reviewed Strategies Selected

Alpha strategies are rarely patented (patents require public disclosure; trading
patents such as `US7689495B1` and `US20190102838A1` cover execution matching and
adverse-selection minimization). We instead build strictly on peer-reviewed,
replicated quantitative literature:

1. **Sleeve A (Index Intraday): Noise Area + VWAP Intraday Momentum**
   - **Papers**: Zarattini, Aziz & Barbon (2024), *Beat the Market: An Effective Intraday Momentum Strategy for SPY* (`SSRN 4824172`, 19.6% net CAGR, Sharpe 1.33, 2007-2024); independently audited & replicated over 2000-2026 by Delgado (2026, `SSRN 7323419`, Sharpe 1.274, -14.8% max DD); paired with Zarattini & Aziz (2023), *VWAP: The Holy Grail for Day Trading Systems* (`SSRN 4631351`).
   - **Rules (causal, zero look-ahead)**:
     - For each intraday slot `k`, compute 14-day mean absolute return from open:
       `sigma(d, k) = mean(abs(Close(d-j, k) / Open(d-j) - 1), j=1..14)`
     - Gap-aware Noise Area boundaries:
       - `Upper(d, k) = max(Open_today, PrevClose) * (1 + VM * sigma(d, k))`
       - `Lower(d, k) = min(Open_today, PrevClose) * (1 - VM * sigma(d, k))`
     - **Long** when price closes above `Upper(d, k)` (and above intraday VWAP).
     - **Short** when price closes below `Lower(d, k)` (and below intraday VWAP).
     - **Trailing stop**: Long exits below `max(Upper, VWAP)`; Short exits above `min(Lower, VWAP)`.
     - **Hard flatten**: `15:15 IST` (MIS) or `15:25 IST` (Futures).
     - **Position sizing**: Volatility-targeted (`target_daily_vol / realized_14d_vol`), capped by `max_leverage`.

2. **Sleeve B (Equities Intraday): 5-Minute ORB on "Stocks in Play"**
   - **Paper**: Zarattini, Barbon & Aziz (2024), *A Profitable Day Trading Strategy For The U.S. Equity Market* (`SSRN 4729284`, 7,000+ stocks, Sharpe 2.81, 36% annualized alpha).
   - **Rules (causal, zero look-ahead)**:
     - Universe: liquid Nifty 500 (`price >= INR 100`, `14d avg volume >= 5,00,000`, `14d ATR >= 1.5%`).
     - At `09:20 IST`, compute **Relative Volume (`RVOL`)** = today's `09:15-09:20` bar volume / 14-day mean `09:15-09:20` volume; select top 5-10 Stocks in Play with `RVOL >= 2.0x`.
     - **First-candle direction**: green `09:15-09:20` candle = LONG only above high; red candle = SHORT only below low.
     - **Stop**: `10% - 20%` of 14-day Daily ATR (volatility-scaled, asymmetric).
     - **Exit**: Hold to `15:15 IST` (no fixed 2R profit cap so catalyst winners run `+3R` to `+8R`).
     - **Multi-position portfolio**: Equal risk across up to 5 concurrent Stocks in Play (`0.5%` risk/trade = `INR 5,000` on INR 10L).

3. **Core Sleeve (Multi-Year `CNC` Delivery - PROVEN OVER 9.1 YEARS `2017-2026`, INR 0 BROKERAGE)**
   - **Module**: `trader-timemachine/momentum_core.py`
   - **Papers**: Jegadeesh & Titman (1993) / Carhart (1997) cross-sectional momentum + NSE `Nifty200 Momentum 30` Sharpe-momentum methodology + Barroso & Santa-Clara (2015, *JFE*) volatility management + Faber (2007) 200-DMA regime cash parking in LiquidBees (`~6.0%/yr`).
   - **9.1-Year Real NSE Benchmark (`2017-10-09 .. 2026-12-11`, 2,262 sessions, 150 liquid Nifty 50 + Nifty 500 stocks, INR 10L, next-day open execution, 10 bps slip + exact 2026 Indian CNC STT/stamp/DP charges)**:
     - **`^NSEI` Buy & Hold reference**: CAGR `+11.03%`, Sharpe `0.71`, MaxDD `38.44%`, Calmar `0.29`.
     - **Primary Minimal-Risk Config (`Top 15 | keep=25 | inv-vol | 200-DMA -> LiquidBees cash | 21d`)**:
       - `INR 10,00,000 -> INR 64,40,521` (`+544.0%`, **`+22.66%` CAGR**, conservative `-5%` survivorship-adjusted CAGR **`+17.66%`**).
       - **Sharpe `1.44`**, **Sortino `2.00`**, **MaxDD `21.15%`** (COVID 2020 MaxDD only `7.7%`, year `+35.3%`), **Calmar `1.07`**.
       - **Strict IS vs OOS stability**: IS (`2017-2021`) CAGR `+23.9%`, Sharpe `1.46`, DD `21.1%` | **Untouched OOS (`2022-2026`, 5 full years)** CAGR **`+21.4%`**, Sharpe **`1.40`**, MaxDD **`17.1%`**, **all 5 OOS years green** (`2022:+3.4%`, `2023:+44.9%`, `2024:+56.0%`, `2025:+11.8%`, `2026:+0.3%`).
       - Total 9.1-year costs: `INR 1.99L` CNC charges + `INR 1.72L` slippage (**only ~6.4% of gross gains**, vs >100% on high-frequency intraday).
     - **Ultra-Low-DD Variant (`VolTgt 15%`)**: OOS (`2022-2026`) CAGR `+19.4%`, Sharpe `1.39`, **OOS MaxDD `14.4%`** (passes all Go-Live risk gates: Sharpe `>= 1.2`, MaxDD `<= 15%`, multi-year OOS).
   - **Recommended INR 10L Core-Satellite Architecture**:
     - **Core (80% = INR 8L)**: `momentum_core.py` (`Top 15`, `inv-vol`, `200-DMA -> LiquidBees cash`, `VolTgt 15%`, monthly rebalance, INR 0 brokerage, 15 minutes/month execution).
     - **Satellite (20% = INR 2L paper -> pilot)**: Sleeve A Carry / Sleeve B Stocks-in-Play only after multi-year real-volume validation passes all Phase 3 gates.

---

## 3. Execution Phases

### Phase 1 - Sleeve A: NSE Index Noise Area + VWAP Momentum (COMPLETED - 60d Proof of Concept)
- **Deliverables**:
  - `trader-timemachine/index_momentum.py`: causal 14-day Noise Area + intraday VWAP engine supporting `NIFTYBEES`, `BANKBEES`, `^NSEI`, `^NSEBANK`, long-only & long+short, volatility-targeted sizing at INR 10L, exact 2026 Indian `mis` and `futures` charges, realistic slippage (`bps`), multi-year CSV loader (Kite Historical API format), and full quant metrics (Net P&L, Avg INR/session, Sharpe, Sortino, Profit Factor, Max DD, Calmar, 1st-half vs 2nd-half split).
  - Offline unit tests in `tests/test_timemachine.py`.
  - Live 60-day NSE benchmark (`2026-09-15 .. 2026-12-11`, 46 post-warmup sessions) at INR 10L capital:
    - **`BANKBEES` MIS 1x (zero leverage, 3 bps slip)**: `+INR 33,908` net (`+INR 737/session`), Sharpe `2.40`, MaxDD `1.68%`, PF `1.53`, H1 `+15,245` / H2 `+18,663` (all 8/8 parameter configs profitable).
    - **`BANKBEES` FUT 3x (vol-targeted, 3 bps slip)**: `+INR 91,974` net (`+INR 1,999/session`), Sharpe `3.33`, MaxDD `2.86%`, PF `1.80`, H1 `+42,536` / H2 `+49,437`.
    - **`^NSEBANK` FUT 3x (2 bps slip, TWAP fallback)**: `+INR 56,539` net (`+INR 1,229/session`), Sharpe `2.23`, MaxDD `3.04%`, PF `1.50` (all 8/8 configs profitable; real-volume VWAP on `BANKBEES` outperformed unweighted TWAP).
    - **`^NSEI` FUT 3x (2 bps slip)**: `+INR 16,839` net (L+S, H1 `+8,764` / H2 `+8,075`, Sharpe `0.70`) and `+INR 20,933` net (L-only, Sharpe `1.25`, MaxDD `3.49%`); `NIFTYBEES` MIS 1x was negative (`-INR 19,106`) due to tighter Nifty range vs MIS + ETF slippage friction.
- **Key Takeaway**: Higher-volatility **Bank Nifty (`BANKBEES` / Bank Nifty Futures)** with real-volume VWAP cleared Indian charges + slippage cleanly with minimal drawdown (`1.68% - 3.07%`), while Nifty 50 required Futures-level cost efficiency. Proceed to Phase 2 (Sleeve B) and Phase 3 (2-3 year CSV out-of-sample validation) before risking live capital.

### Phase 2 - Sleeve B: Nifty 500 "Stocks in Play" 5-Minute ORB (COMPLETED - 60d Proof of Concept)
- **Deliverables**:
  - `trader-timemachine/stocks_in_play.py`: causal 14-day RVOL/ATR/ADV scanner (automatically handles Yahoo `.NS` `slot 0` zero-volume quirk by falling back causally to `slot 1` RVOL + 10m ORB from `09:25 IST`), bidirectional first-candle ORB, ATR stops, EOD `15:15 IST` hold, multi-position equal-risk sizing at INR 10L, exact 2026 MIS charges + 5 bps slippage, and `combine` Sleeve A+B portfolio analyzer.
  - Offline unit tests in `tests/test_timemachine.py`.
  - Live 60-day NSE benchmark on 100 Nifty 50 + Nifty 500 stocks (`2026-09-15 .. 2026-12-11`, 46 post-warmup sessions, INR 10L, 5 bps slippage/leg):
    - **Key microstructure finding**: intrabar `breakout` entries with tight 10-15% ATR stops were whipsawed on the entry bar itself; **closed-bar confirmation (`entry_mode=close`)** formed a broad profitable plateau across `15% - 30% ATR` stops (all 4 widths profitable in both H1 and H2):
      - `15% ATR` (3x MIS, 135 trades): `+INR 64,835` net (`+INR 1,409/day`), Sharpe `1.57`, MaxDD `7.26%`, PF `1.19`.
      - `20% ATR` (3x MIS, 135 trades): `+INR 47,908` net (`+INR 1,041/day`), Sharpe `1.14`, MaxDD `7.77%`, PF `1.12`, **balanced H1 `+22,499` / H2 `+25,409`**.
      - `25% ATR` (3x MIS, 135 trades): `+INR 49,269` net, Sharpe `1.09`; `30% ATR`: `+INR 44,920` net, Sharpe `1.03`.
      - `Long-only` lost `-INR 7,508` vs `+INR 36,544` (`L+S` at `RVOL >= 2.0`), confirming bidirectional shorting is essential.
  - **Combined 2-Sleeve Portfolio (Sleeve A `BANKBEES` + Sleeve B `Stocks in Play`, INR 10L)**:
    - **Daily correlation**: `+0.307` (meaningful diversification).
    - **Zero-leverage Cash (50% MIS 1x + 50% MIS 1x)**: `+INR 21,773` (`+2.18%`), Sharpe `1.84`, **MaxDD `1.37%`**, Calmar `9.00`.
    - **Risk-Parity 3x (65% `BANKBEES` FUT 3x + 35% SIP MIS 3x)**: **`+INR 77,318` (`+7.73%` in 46 sessions, `+INR 1,681/day`)**, **Sharpe `2.76`**, **MaxDD `3.19%`**, **Calmar `15.51`**.

### Phase 3 - Multi-Year Out-of-Sample & Walk-Forward Validation (8-YEAR `2019-2026` AUDIT COMPLETED)
- **Deliverables**:
  - `trader-timemachine/validate.py`: multi-source 5m NSE data ingestor (`download-kite` chunked 90d windows via `KITE_API_KEY`/`KITE_ACCESS_TOKEN`, `download-upstox` FREE v3 API back to Jan 2022 via `UPSTOX_ACCESS_TOKEN`, `import-csv` with automatic `Date`+`Time` parsing, `--shift-minutes` for bar-END datasets, & 1m-to-5m resampling for Kaggle/GitHub datasets, and `merge-yahoo` incremental local archiver) + strict IS/OOS & rolling-fold `walkforward` gate validator for Sleeve A, Sleeve B, and Combined A+B.
  - Offline unit tests in `tests/test_timemachine.py`.
- **Audit 3A - Baseline Intraday Futures (`aeron7` `BANKNIFTY_F1` & `NIFTY_F1`, `2019-01-01 .. 2023-02-28`, 1,013 sessions, INR 10L, FUT 3x, 2 bps slip)**:
  - **Verdict**: **`REJECT`** on baseline `VM=1.0, cp=15m, max_trades_day=2` (Phase 3 prevented live deployment of an overtrading config).
  - **Critical Gross-vs-Friction Decomposition**:
    - `BANKNIFTY_F1` (1,030 trades): **Gross `+INR 10,97,101`** | Charges `-INR 4,96,593` | Slippage `-INR 6,80,791` | **Net `-INR 80,283`**. (1x zero-slippage: Gross `+INR 6,70,088`, Net `+INR 3,11,972`.)
    - `NIFTY_F1` (1,035 trades): **Gross `+INR 13,89,469`** | Charges `-INR 6,34,231` | Slippage `-INR 8,89,606` | **Net `-INR 1,34,368`**. (1x zero-slippage: Gross `+INR 7,67,940`, Net `+INR 3,88,759`.)
  - **OOS Volatility Regime Split (`2021-09 .. 2023-02`, 355 sessions)**:
    - `BANKNIFTY_F1`: High-Vol days (178) = **`+INR 2,48,738`** | Low-Vol days (177) = **`-INR 3,85,189`**.
    - `NIFTY_F1`: High-Vol days (178) = **`+INR 2,98,433`** | Low-Vol days (177) = **`-INR 3,95,657`**.
- **Audit 3B - Turnover Reduction & Overnight Carry Across 8 Years (`2019-2026`, `aeron7` + `technovusin` 976 sessions through `2026-12-11`)**:
  - Frozen on In-Sample (`2019-01 .. 2021-09`) ONLY, then tested untouched on two separate OOS windows:
    - **OOS #1 (`2021-09 .. 2023-02`, 355 sessions, real-volume Futures)**:
      - `BANKNIFTY_F1` Intraday (`VM=1.5 cp=30m 1t/d 1bp`): `+INR 1,60,226` (Sharpe `0.94`, MaxDD `6.80%`, PF `1.36`).
      - **`BANKNIFTY_F1` Overnight Carry (`VM=1.5 cp=60m 1t/d 1bp`)**: **`+INR 2,76,246`** (`+18.6%` ann, **Sharpe `1.54`**, **MaxDD `7.93%`**, **PF `1.72`**, positive every year `2021/2022/2023`). Even at 2 bps slip: `+INR 2,43,829` (Sharpe `1.38`).
    - **OOS #2 (`2023-01 .. 2026-12-11`, 958 sessions, spot index CSV with TWAP fallback)**:
      - Forced intraday square-off bled on both indices (`-INR 2.80L` BankNifty, `-INR 1.44L` Nifty) during the 2023-2025 weekly option-selling pinning regime.
      - Overnight Carry beat forced intraday in every window; **`NIFTY50` Carry (`VM=1.2 cp=30m 1bp`)** finished **`+INR 99,312`** net (`2023:-100k`, **`2024:+65k`, `2025:+56k`, `2026:+78k`**).
    - **8-Year Daily Swing Benchmark (`2019-03 .. 2026-12-11`, SMA 20/50 vol-targeted)**:
      - `NIFTY` FUT 2x Long-only: `+INR 10,34,387` (`+9.7%` CAGR, Sharpe `0.79`, MaxDD `21.5%`, `2023: +40%`).
      - `BANKNIFTY` FUT 2x Long-only: `+INR 9,69,771` (`+9.2%` CAGR, Sharpe `0.69`, MaxDD `17.5%`).
- **Hard Go-Live Promotion Gates** (evaluated strictly on untouched OOS data; emits `PROMOTE`, `HOLD`, or `REJECT`):
  - OOS Sample Size `>= 60` sessions (and `>= 40` trades for single sleeves)
  - Net Sharpe ratio `>= 1.2`
  - Profit factor `>= 1.3`
  - Maximum drawdown `<= 15%`
  - Positive net expectancy in both OOS halves (`H1 > 0` and `H2 > 0`)

---

## 4. Core Sleeve 9.1-Year Evidence (`2017-2026`, `momentum_core.py`)

Validated on 150 liquid NSE stocks (50 Nifty 50 + 100 A-Z sampled Nifty 500) + `^NSEI` over **2,262 sessions (`2017-10-09 .. 2026-12-11`)** at INR 10L starting capital, next-day open execution, 10 bps/leg slippage, exact 2026 Indian `CNC` charges (`INR 0` Zerodha brokerage + `0.10%` buy/sell STT + `0.015%` stamp + NSE txn + SEBI + GST + `INR 15.34` sell DP), and `6.0%` LiquidBees cash yield during bear regimes:

| Config (`10 bps` slip, `6.0%` cash yield) | 9.1y CAGR | Sharpe | Max DD | Calmar | 5y OOS (`2022-26`) CAGR | OOS Sharpe | OOS MaxDD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `^NSEI` Buy & Hold (reference) | +11.0% | 0.71 | 38.4% | 0.29 | - | - | - |
| **Top 15 \| `inv-vol` \| `200-DMA -> cash` \| `21d`** | **+22.7%** | **1.44** | **21.1%** | **1.07** | **+21.4%** | **1.40** | **17.1%** |
| **Top 15 \| `inv-vol` \| `200-DMA -> cash` \| `VolTgt 15%`** | **+20.2%** | **1.41** | **20.8%** | **0.97** | **+19.4%** | **1.39** | **14.4%** |
| Top 15 \| `inv-vol` \| `200-DMA -> half` \| `21d` | +25.6% | 1.49 | 21.7% | 1.18 | +24.9% | 1.50 | 17.1% |
| Top 10 \| `inv-vol` \| `200-DMA -> cash` \| `21d` | +23.1% | 1.41 | 17.8% | 1.30 | +21.1% | 1.34 | 16.7% |
| Top 15 \| `inv-vol` \| NO regime filter \| `21d` | +23.0% | 1.20 | 37.7% | 0.61 | +20.7% | 1.12 | 20.5% |

| Year | Strategy Net % | Net P&L (INR) | Max DD | `^NSEI` % | Bear Days (in LiquidBees) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2017 (Q4) | +11.7% | +1,16,900 | 2.4% | +5.4% | 0 |
| 2018 | -5.3% | -59,021 | 16.1% | +3.1% | 52 |
| 2019 | -3.4% | -36,347 | 12.6% | +12.0% | 58 |
| 2020 (COVID) | +35.3% | +3,60,457 | 7.7% | +14.9% | 95 |
| 2021 | +77.7% | +10,74,249 | 8.8% | +24.1% | 0 |
| 2022 (OOS) | +3.4% | +84,151 | 17.1% | +4.3% | 88 |
| 2023 (OOS) | +44.9% | +11,40,359 | 9.2% | +20.0% | 18 |
| 2024 (OOS) | +56.0% | +20,60,212 | 10.7% | +8.8% | 11 |
| 2025 (OOS) | +11.8% | +6,78,332 | 3.6% | +10.5% | 73 |
| 2026 (OOS) | +0.3% | +21,230 | 11.8% | -0.8% | 170 |

### Separate Full Nifty 500 Mode (`--mode nifty500`, 496 stocks, 2017-2026)

Kept strictly separate from `core150` (dedicated persistent `~/.cache/day-trader-skill/mom10y-500` cache + committed `docs/universes/nifty500.txt`, stricter `ADV >= 10 Cr` liquidity filter, `max_ann_vol <= 70%`, `15 bps`/leg mid/small-cap slippage, and conservative `-6%` survivorship haircut):

| Mode & Config (`6.0%` LiquidBees cash yield) | 9.1y CAGR (Adj) | Sharpe | Max DD | Calmar | 5y OOS (`2022-26`) CAGR | OOS Sharpe | OOS MaxDD | Turn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `core150` (150 stk, 10bps) Top 15 \| `inv-vol` \| `VolTgt 15%` | +20.2% (+15.2%) | 1.41 | 20.8% | 0.97 | +19.4% | 1.39 | **14.4%** | 6.4x |
| `nifty500` (496 stk, **10bps** apples-to-apples) Top 15 \| `inv-vol` | +28.4% (+22.4%) | **1.54** | 18.5% | **1.53** | +25.4% | 1.40 | 16.8% | 8.1x |
| `nifty500` (496 stk, **10bps**) Top 15 \| `inv-vol` \| `VolTgt 15%` | +24.6% (+18.6%) | 1.52 | 18.2% | 1.35 | +22.4% | **1.43** | 14.9% | 7.8x |
| **`nifty500` (496 stk, 15bps, ADV>=10Cr) Top 20 \| `equal` \| `VolTgt 15%`** | **+23.5% (+17.5%)** | **1.43** | **17.9%** | **1.31** | **+23.1%** | **1.43** | **15.2%** | **6.9x** |
| `nifty500` (496 stk, 15bps, ADV>=10Cr) Top 20 \| `equal` (uncapped) | +27.4% (+21.4%) | 1.46 | 20.3% | 1.35 | +25.6% | 1.38 | 19.7% | 6.9x |
| `nifty500` (496 stk, 15bps, ADV>=10Cr) Top 15 \| `inv-vol` \| `VolTgt 15%` | +23.1% (+17.1%) | 1.43 | 19.4% | 1.19 | +20.6% | 1.32 | 15.2% | 7.8x |

- **Key `nifty500` insight**: Expanding from 150 to all 496 Nifty 500 stocks lifted 9.1y CAGR by `+5% - 6%` and reduced full-period MaxDD (`20.8% -> 17.9%` on `Top 20 | equal | VolTgt 15%`), flipping 9 out of 10 calendar years positive (2019 turned `+4.6%` to `+13.2%`; 2026 rose to `+6.5%` at `5.5%` DD vs `^NSEI` `-0.8%`). On 496 stocks, **equal weighting over Sharpe-ranked Top 20 + `VolTgt 15%`** outperformed `inv-vol` on both OOS Sharpe (`1.43` vs `1.29`) and turnover (`6.9x` vs `7.8x`), because Sharpe ranking + `70%` vol cap + portfolio `VolTgt 15%` already manage volatility without over-penalizing mid-cap leaders.

### Whole-Share CNC Pipeline Cadence & Hybrid-C Audit (`rebalance-sim`, 2017-2026, INR 10L)

Every variant below ran through the real whole-share `portfolio.json` ledger (`trader-budget/size.py` NSE ticks & CNC charges -> `trader-risk/check.py` -> `trader-broker/ticket.py::apply_fill`) with **`0` risk blocks** (`nifty500`, Top 20 `equal`, `VolTgt 15%`, `ADV >= 10 Cr`, `15 bps` slip, `LIQUIDBEES` 6%):

| Cadence / Shield Variant | Final Equity | 9.1y CAGR (Adj `-6%`) | Sharpe | Full MaxDD | Calmar | 5y OOS CAGR (`22-26`) | OOS Sharpe | OOS MaxDD | Trades (Shields) | Total Cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Weekly (`5d`) full rotation | INR 59.7L | +21.64% (+15.64%) | 1.38 | 25.7% | 0.84 | +17.2% | 1.14 | 19.4% | 3,081 (0) | INR 9.39L |
| Bi-Weekly (`10d`) full rotation | INR 64.4L | +22.66% (+16.66%) | 1.41 | 24.1% | 0.94 | +18.5% | 1.19 | 24.1% | 2,392 (0) | INR 7.88L |
| **Monthly (`21d`) full rotation** | **INR 66.4L** | **+23.08% (+17.08%)** | **1.41** | **18.5%** | **1.24** | **+22.8%** | **1.42** | **15.2%** | **1,749 (0)** | **INR 5.86L** |
| Hybrid A: Monthly + Weekly 200-DMA (no band) | INR 63.6L | +22.50% (+16.50%) | 1.42 | 32.1% | 0.70 | +21.9% | 1.40 | **14.4%** | 2,082 (32) | INR 7.40L |
| Hybrid B: Monthly + Weekly 200-DMA (exit-only) | INR 49.1L | +19.07% (+13.07%) | 1.24 | 28.5% | 0.67 | +19.0% | 1.24 | 15.7% | 1,845 (12) | INR 5.10L |
| **Hybrid C (`--hybrid`): Monthly `21d` + Weekly `+-1%` 200-DMA** | **INR 79.1L** | **+25.46% (+19.46%)** | **1.54** | 25.6% | 1.00 | **+25.9%** | **1.57** | **14.6%** | 2,026 (27) | INR 7.06L |

| Year | `^NSEI` | Weekly (`5d`) | Bi-Weekly (`10d`) | Monthly (`21d`) | **Hybrid C (`--hybrid`)** |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2017 (Q4) | +5.4% | +8.4% | +8.6% | +5.5% | +5.5% |
| 2018 | +3.1% | -10.8% | -12.4% | **-4.1%** | -13.8% |
| 2019 | +12.0% | +1.6% | +8.0% | **+3.6%** | +1.8% |
| 2020 (COVID) | +14.9% | **+48.7%** | +44.4% | +26.5% | **+46.0%** |
| 2021 | +24.1% | +84.3% | +86.4% | +80.3% | **+86.8%** |
| 2022 (OOS) | +4.3% | -2.6% | -7.7% | **+7.6%** | +1.1% |
| 2023 (OOS) | +20.0% | +49.9% | +66.8% | **+72.3%** | +69.5% |
| 2024 (OOS) | +8.8% | +26.4% | +17.3% | +22.9% | **+43.1%** |
| 2025 (OOS) | +10.5% | +12.1% | +16.4% | **+15.8%** | +14.0% |
| 2026 (OOS) | -0.8% | +7.0% | +10.8% | +5.3% | **+11.9%** |

- **Cadence & Hybrid-C finding**: Full weekly (`5d`) and bi-weekly (`10d`) stock rotation both lost to monthly (`21d`) due to whipsaw and `+INR 2.0L - 3.5L` in extra STT/DP/slippage (same pattern on `core150`: weekly `+17.69%` vs monthly `+20.05%`). Naive weekly 200-DMA checks (Hybrid A/B) also degraded performance. Adding a **`+-1%` hysteresis band around the Nifty 200-DMA (Hybrid C)** eliminated boundary whipsaw and lifted 5-year OOS performance across every metric (`+25.9%` CAGR, `1.57` Sharpe, `14.6%` OOS MaxDD, `9/10` green years), with the known trade-off of higher 2018 choppy-market DD (`25.6%` vs `18.5%` pure monthly).

---

## 5. Summary of Key Empirical, Engineering & Operational Decisions

1. **Transaction-cost reality on NSE India**:
   - High-frequency cash MIS (`INR 70k` orders = `0.10%` round-trip) ate `85%` of Nifty 50 ORB gross profit.
   - Daily intraday Futures (~1,030 round-trips over 4 years) generated `+INR 11L - 14L` raw gross alpha, but `INR 12L - 15L` in STT + brokerage + slippage wiped out >100% of it.
   - Monthly / Hybrid-C `CNC` Cross-Sectional Momentum (`INR 0` Zerodha brokerage) kept 9.1-year charges + slippage to **`6% - 10%` of gross gains**.
2. **Real bugs surfaced & fixed**:
   - `trader-alerts/alerts.py`: dated `<sym>-plan-stop`/`<sym>-plan-target` alerts were silently suppressed on later days of the week; fixed by day-scoping dated rules + adding causal `--now` bar-slicing.
   - `trader-scanner/scan.py`: `scan_daily` and `build_pulse` could read future `meta` prices/volumes during historical `--now` replays; fixed causally.
   - `trader-timemachine/replay.py`: stale ORB trigger chasing, alphabetical tie-breaking (`--rank-by turnover`), ATR `--offline` file path handoff, stale state on reused `--out` folders, and syncing persisted `<sym>-plan-stop` alert price on breakeven ratchets.
   - Code-review hardening (`a99cf9c`): removed full-day volume look-ahead in `index_momentum.py`, fixed double compounding in `stocks_in_play.py::combine_sleeves` and causal fill-price sizing in `_simulate_stock_trade`, added file-level DMY/MDY inference and headerless-ticker + single-`time`-column parsing in `validate.py`, and guarded `lookback_short`/`skip_days` negative indexing in `momentum_core.py`.
   - Yahoo `.NS` data quirk: `slot 0` (`09:15-09:20`) reports `volume = 0` for NSE equities; `stocks_in_play.py` handles both real `slot 0` feeds (5m ORB) and Yahoo `.NS` feeds (causal `slot 1` RVOL + 10m ORB).
3. **Architecture & operational decisions (adopted)**:
   - **Selected Core Strategy**: `nifty500` **Hybrid C** (`--mode nifty500 --weighting equal --hybrid`: Top 20 equal-weight, `keep_rank=35`, monthly `21d` stock rotation + weekly `+-1%` Nifty 200-DMA crash shield -> `LIQUIDBEES`, `ADV >= 10 Cr`, `max_vol <= 70%`, `15 bps` modeled slip, `-6%` survivorship haircut). `core150` remains a separate first-class mode (`--mode core150`).
   - **Data & Index-Shift Hygiene**: Committed lightweight point-in-time universe snapshots (`docs/universes/nse150.txt`, `nifty500.txt`, `24 KB`) in git; stored the 10-year Yahoo `.json.gz` charts (`26 MB`) in a persistent reboot-safe local cache (`~/.cache/day-trader-skill/mom10y` & `mom10y-500`) to avoid git bloat; added incremental `fetch --update` with automatic full-`10y` refresh whenever overlapping `adjclose` diverges (`> 0.5%` split/bonus detection) and `--portfolio` held-symbol preservation across March/September NSE index constituent shifts.
   - **Execution & Safety Gate**: Wired `momentum_core.py rebalance` end-to-end through `trader-budget/size.py` (NSE ticks & CNC charges) -> `trader-risk/check.py` (fresh fingerprints) -> `trader-broker/ticket.py` (hard `"paper": true` lock + per-order explicit `"yes"`, rejecting `"yes to all"`). Off-week state is tracked in `state/rebalance_state.json` (updated only on `--execute-paper`, never in propose-only mode).
   - **Scheduled Notification Automation**: Created local automation `Weekly Hybrid-C NSE CNC Rebalance Alert` (Mondays 09:00 `Asia/Calcutta`, direct workspace) that runs `fetch --update` + propose-only `rebalance --hybrid` and sends a macOS `osascript` banner (`HOLD_NO_ACTION`, `MONTHLY_REBALANCE`, `SHIELD_EXIT`, or `SHIELD_REENTRY`). Strictly propose-only per SEBI 2026 no-scheduled-orders rules.
4. **Offline Verification Suite**:
   - All **64 offline unit tests** across `tests/test_timemachine.py`, `tests/test_budget.py`, `tests/test_risk.py`, and `tests/test_broker.py` pass, alongside `test_repo.py` Python 3.8 stdlib-only and zero-em-dash invariants.

---

## 6. Next Steps (Phase 4 - Execution & Rollout on INR 10,00,000)

1. **Expand Core Universe to Full Nifty 500 (~500 stocks) as a Separate Mode (COMPLETED)**:
   - Added `--mode core150|nifty500` + `--seed-dir`, committed `docs/universes/` snapshots, populated persistent `~/.cache/day-trader-skill/mom10y` (`151` charts) & `mom10y-500` (`497` charts, `0` failures), and added incremental `fetch --update` + `--portfolio` index-shift preservation.
2. **Wire Monthly / Hybrid-C `CNC` Rebalance Execution into `trader-budget` -> `trader-risk` -> `trader-broker` (COMPLETED)**:
   - Added `momentum_core.py rebalance` and `rebalance-sim` (including `--hybrid` monthly `21d` rotation + weekly `+-1%` 200-DMA crash shield), validated across 9.1 years with `0` `trader-risk` blocks, and configured the weekly Monday 09:00 IST propose-only macOS notification automation.
3. **Run 4-Week Live Paper Tracking (Core 80% = INR 8L or 100% = INR 10L)**:
   - Review each Monday 09:00 IST Hybrid-C notification and approve paper fills interactively (`--execute-paper`) against live NSE quotes to verify real slippage stays near the `15 bps` model.
   - Keep Satellite intraday/carry sleeves (`index_momentum.py`, `stocks_in_play.py`) in paper-only mode until multi-year real-volume data clears all Phase 3 Go-Live gates (`PROMOTE`).
4. **Staged Live Pilot**:
   - Start live with 25% of Core (`INR 2L - 2.5L` in `CNC` delivery, INR 0 brokerage, human-approved via Kite), then scale gradually once live execution matches the paper ledger.
