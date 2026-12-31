# Live board rules

Use US trading sessions. Windows include the current session unless a lag is specified. Comparisons are strict where shown. Missing inputs stay unknown.

## The four lights

- **L1 — Trend.** The S&P 500 closing level is strictly below its simple average over 200 closes.
- **L2 — Volatility.** The mapped VIX close is strictly above the 80th percentile of the last 252 mapped values. All 252 values are required. The percentile uses linear interpolation between adjacent sorted observations.
- **L3 — Realized volatility.** Compute daily log returns of S&P 500 closes. The sample standard deviation of the last 20 returns must exceed 1.5 times that of the last 252 returns. Both windows must be complete. Each sample variance uses a divisor of n − 1.
- **G2 — Credit.** Let H be the US high-yield option-adjusted spread in percentage points. Use the latest observation available through the previous trading session. VIX uses the current session as its cutoff. For either series, an observation more than three trading sessions older than its cutoff is missing.

G2 requires all three tests below. Round each computed quantity to nine decimal places before comparison, following Python round. These constants define the rules and are not observed spread values.

| Condition | Test |
| --- | --- |
| Rebound from the 60-session low | (H today − minimum H over 60 sessions) / minimum H ≥ 0.15 |
| Momentum over 20 sessions | (H today − H 20 sessions ago) / H 20 sessions ago ≥ 0.075 |
| Pullback from the 10-session high | maximum H over 10 sessions − H today ≤ 0.15 percentage points |

The rolling high and low require complete windows. Momentum needs both endpoints. A nonpositive denominator makes that ratio unknown. Any failed test turns G2 off. If none fails but any is missing, G2 is unknown. See [the calculation](wprime/calc.py) and [constants](wprime/constants.py).

## W′ and the display

W′ uses G2 in the legacy credit slot. The frozen combiner counts available lights, including the optional breadth light L5 when present. L5 is unavailable on the current board. With fewer than four available readings, W′ is unknown. Otherwise W′ is on when at least two lights are on.

Yellow directly reports G2. Red starts off. W′ on turns red on immediately and resets the off counter. While red is on, each confirmed W′ off advances the counter. The third consecutive off reading clears red. A missing session or unknown W′ displays no red reading and resets the counter while retaining the underlying latch. Red takes precedence in the combined display. See `project_b0` and `wpd_tier` in [the site builder](web_build/build.py).

## Long-term trend R

R is on exactly when today’s S&P 500 close is below today’s 200-session simple average **and** that average is below the 200-session average 20 trading sessions ago. Both averages require complete windows. The site uses exact fractions of the recorded decimal closes. R is independent of the light count.
