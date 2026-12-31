# Market Weather

Market Weather records US market pressure after each trading day and publishes a dated reading.
It is the working counterpart of Ethan’s board in the Northline novels by Lin Stonebridge.

[Live board](https://stonebridgelin.github.io/market-weather-web/?lang=en#/today) · [Four lights](https://stonebridgelin.github.io/market-weather-web/four-lights/) · [Daily records](https://github.com/stonebridgelin/market-weather-site)

**Measures pressure. Does not predict market direction. Not financial advice.**

## Reading the board

The live rules differ from the novels’ simplified v1 board.

- **L1** lights when the S&P 500 closes below its 200-session average.
- **L2** lights when the VIX exceeds its trailing 252-session 80th percentile.
- **L3** lights when 20-session realized volatility exceeds 1.5 times its 252-session counterpart.
- **G2** lights when high-yield credit spreads meet all three rebound, momentum and proximity conditions in [RULES.md](RULES.md).

Yellow tracks G2. With all four readings available, two or more lights switch red on.
Red clears after three consecutive confirmed readings below that threshold. R is a separate long-term trend indicator.

## Check one day

1. Open [Verify](https://stonebridgelin.github.io/market-weather-web/?lang=en#/verify) and note the date, payload line number and hash.
2. In the [attestation repository](https://github.com/stonebridgelin/market-weather-site/tree/main/attest), use the corresponding commit. Hash the original bytes of that line of `rwarn_forward_payloads.jsonl` with SHA-256, excluding the line ending. Compare with the displayed digest and `day_list.csv`. Reformatting JSON changes the bytes.
3. For the same date, verify the RFC 3161 response against its request and the timestamp authority’s certificate chain. Check the message imprint against the daily attestation digest and match the attestation’s payload hash to step 2. A timestamp establishes when the commitment existed. It does not validate the market inputs.

## Run locally

Use Linux, Python 3.12, uv, Node.js 22, npm, Git, Bash and OpenSSL. With dependencies already cached, these commands also work offline.

```sh
uv sync --frozen --python 3.12
npm --prefix web ci --no-audit --no-fund
npm --prefix web run build
cp -R web/src/four-lights web/dist/
npm --prefix web test
uv run --no-sync python -m pytest -q
```

Run `npm --prefix web run dev` and open the printed local URL. The companion page works without data. To display readings, supply your own site JSON under `web/public/data/`. The tests use local fixtures.

This source snapshot contains no market data, private settings or credentials. Obtain your own inputs and follow each provider’s terms. Without the optional AI seed, unavailable history stays missing. The frozen engine and parameter module are included at the paths registered in `fwd/fwd_params.json`. To run the calculations, supply your own market data and local configuration. Internal production audit documents are excluded.

To calculate L1, L2, L3, G2 and W′ from synthetic inputs without any market data or configuration, run `uv run --no-sync python -m pytest -q tests/test_public_engine.py`.

Code comments are in Chinese. Registered recorder files retain their original bytes so their SHA-256 hashes remain verifiable. The [MIT license](LICENSE) covers the code and grants no market data rights.
