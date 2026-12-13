# NSE Universe Snapshots (Core-150 & Full Nifty 500)

Captured on **2026-12-13** from NSE public index constituent CSVs (`ind_nifty50list.csv` and `ind_nifty500list.csv`).

| File | Mode | Count | Description |
| --- | --- | ---: | --- |
| `nse150.txt` | `--mode core150` | 150 | 50 Nifty 50 + 100 evenly A-Z sampled Nifty 500 equities |
| `nifty500.txt` | `--mode nifty500` | 496 | Full NSE Nifty 500 equity constituent list |

## Why universe lists are committed (while charts live in `~/.cache/day-trader-skill/`)

- Universe lists are tiny (`24 KB` total), text-diffable, and establish a **point-in-time constituent history** going forward so future backtests avoid survivorship bias (`SSRN 7600719`).
- The 10-year Yahoo `.json.gz` daily charts (`~26 MB` for 497 files) are stored in a persistent local cache (`~/.cache/day-trader-skill/mom10y` and `~/.cache/day-trader-skill/mom10y-500`) that survives macOS reboots without bloating git history on every monthly refresh.

## Handling Semi-Annual NSE Index Shifts (March & September)

1. Refresh the constituent list via `trader-scanner/scan.py universe --index nifty500 --out docs/universes/nifty500.txt`.
2. Update your persistent chart cache incrementally (appends only recent bars via `range=1mo`, automatically triggering a full `10y` refresh only if a stock split or special dividend altered `adjclose`):
   ```bash
   python3 trader-timemachine/momentum_core.py fetch --mode nifty500 --update --portfolio trader/portfolio.json
   ```
3. Passing `--portfolio trader/portfolio.json` guarantees that any currently held stock removed from Nifty 500 still has its daily bars updated until exited cleanly, while new entries are selected only from the current index universe.
