# Tesla Model 3 / Model Y pricing scraper

Pulls every currently offered Model 3 and Model Y trim from tesla.com (US) with cash price, every
option price per trim, the full loan grid and the full lease grid. One run takes about 35 seconds.

```bash
venv/bin/python tesla_pricing.py                          # live scrape -> data/<today>/
venv/bin/python tesla_pricing.py --offline data/2026-11-18 # recompute from the saved raw JSON
venv/bin/python tesla_pricing.py --models m3              # just one model
```

Needs the automation Chrome on CDP port 9333 (start one with `google-chrome --remote-debugging-port=9333`).
tesla.com is behind Akamai bot protection: curl and curl_cffi (Chrome TLS impersonation) both get 403, a real
browser does not. The scraper opens its own tab, reads the data and closes the tab.

## Output (`data/<date>/`)

| File | What |
|---|---|
| `summary.md` | Readable tables: cash, loan (excellent credit), every lease, paid options, self-check |
| `trims.csv` | Trim code, name, price, range, top speed, 0-60 |
| `cash.csv` | Vehicle price, destination ($1,390), order fee ($250), total before tax |
| `options.csv` | Every option on every trim (paint, wheels, interior, seats, tow hitch, FSD/EAP...) with its price on that trim (Tesla's per-trim rules applied, e.g. paint free on Performance) |
| `loan.csv` | Every term (36-84) x credit tier (Excellent/Very Good/Good/Fair) x down payment (Tesla default, $0, 10%, 20%): APR (promo vs standard), monthly, total interest, lender |
| `lease.csv` | Every term x miles/yr x down (Tesla default $3,000, and $0): monthly (pre-tax), money factor, APR equivalent, residual %, buyout, acquisition/disposition fees, total cost, effective monthly |
| `incentives.csv` | State and other incentives as Tesla encodes them (amount and conditions) |
| `self_check.csv` | Tesla's own computed default payment per trim vs ours |
| `raw/` | The untouched page data and finance JSON, so anything can be recomputed offline |

`per_1000_options_monthly` in loan/lease: how much each $1,000 of options adds to that monthly payment.

## How it works

1. The `/model3/design` and `/modely/design` pages embed the whole price book in `window.tesla.DSServices`
   (the "Lexicon": every option code, its price, per-trim price rules, fee rules, incentives).
2. From inside the page it fetches `/configurator/api/v4/get-finplat-lexicon?modelCode=..&trimCode=..` per trim:
   every loan and lease product (terms, APR by credit tier and down %, promo "subvented" rates, money factors,
   residuals, mileage tiers, overage charge).
3. Payments are computed in Python with the formulas Tesla's calculator uses (checked against the page's own
   numbers):
   - **Loan:** amount financed = price + destination - down. Standard amortization, but interest accrues for 45 days
     before the first payment (`principal x (1 + APR x 15/365)`). APR = the promo (subvented) rate for that term and
     credit tier when there is one, else the standard rate. Rounded to whole dollars (banker's rounding).
   - **Lease:** cap cost = price + destination - down; residual = (price + destination) x residual %;
     monthly = (cap - residual)/term + (cap + residual) x money factor. Pre-tax. The $695 acquisition fee is due at
     signing, not capitalized.
4. **Self-check:** after loading, it flips the page to the Lease and Finance tabs and reads Tesla's own computed
   monthly for each trim's default from the page's Redux store, then compares. On 2026-11-18 all 17 matched
   (Model Y L has no lease product, Tesla hides it on the lease tab).

## Limits / assumptions

- US only. Delivery location is whatever Tesla geolocates (shown in `summary.md`; a California city when written).
  Sales tax, registration and doc fees are not included (Tesla's page excludes them too).
- Payments are for each trim's base config. Add options with `per_1000_options_monthly`.
- Not included yet: inventory (actual cars in stock, often discounted). The inventory API answers from the page
  but the old query format returns 0 results; it needs the current query shape.
- Accessories and chargers (Wall Connector $635 etc.) are not scraped.
