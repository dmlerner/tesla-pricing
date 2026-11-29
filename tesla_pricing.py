#!/usr/bin/env python3
"""Scrape Tesla Model 3 / Model Y US pricing: every trim, option prices, cash, loan and lease.

How it works (fast: two page loads + a handful of JSON fetches, ~30 s total):
  1. tesla.com is behind Akamai bot protection, so plain HTTP clients get 403. We drive the
     logged-in automation Chrome (CDP on :9333) and open each /<model>/design page in a new tab.
  2. The page embeds the whole price book in `window.tesla.DSServices` ("Lexicon": every option
     code with its price and per-trim price rules, plus fees/incentives). From inside the page we
     fetch `/configurator/api/v4/get-finplat-lexicon` per trim, which holds every loan and lease
     product (terms, APRs incl. promo "subvented" rates by credit tier, money factors, residuals,
     mileage tiers).
  3. Payments are then computed locally in Python with Tesla's own formulas (verified against the
     page's calculator to the cent), so we can produce the full grid (every term x credit tier x
     down payment, every lease term x mileage) without clicking through the UI.
  4. Self-check: the page's Redux store holds Tesla's own computed monthly payment for each trim's
     default lease and loan; we read it and compare to ours. Mismatches are reported.

Usage:
  venv/bin/python tesla_pricing.py                 # scrape + compute -> data/<date>/
  venv/bin/python tesla_pricing.py --offline DIR   # recompute from a saved raw dump
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODELS = {"m3": "model3", "my": "modely"}
CDP = "http://localhost:9333"

# Tesla calculator constants observed in the page's finplat calculator inputs (2026-11-18).
DAYS_TO_FIRST_PAYMENT = 45  # loan: interest accrues 15 days beyond a normal 30-day first period
LOAN_DOWN_GRID = ["default", 0, 0.10, 0.20]  # $ default, $0, 10% and 20% of purchase price
LEASE_DOWN_GRID = ["default", 0]


# ----------------------------------------------------------------------------- scrape (browser)

FETCH_JS = "async u => { const r = await fetch(u, {credentials: 'include'}); return [r.status, await r.text()]; }"


def _store_js() -> str:
    # Find the Redux store via the React fiber tree and return selected slices.
    return r"""() => {
      if (!window.__tpStore) {
        for (const el of document.querySelectorAll('body *')) {
          const k = Object.keys(el).find(k => k.startsWith('__reactContainer') || k.startsWith('__reactFiber'));
          if (!k) continue;
          let f = el[k]; if (f && f.stateNode && f.stateNode.current) f = f.stateNode.current;
          let n = 0;
          while (f && n < 5000) {
            const p = f.memoizedProps;
            if (p && p.store && p.store.getState) { window.__tpStore = p.store; break; }
            f = f.child || f.sibling || (f.return && f.return.sibling); n++;
          }
          if (window.__tpStore) break;
        }
      }
      if (!window.__tpStore) return null;
      const s = window.__tpStore.getState();
      const per = (((s.Pricing || {}).calculatorResult || {}).data || {}).apiResultsPerTrim || {};
      const out = {};
      for (const [t, v] of Object.entries(per)) {
        const fp = v.finplat || {};
        const o = ((v.result || {}).finplat || {}).output || {};
        out[t] = {summary: fp, inputs: o.inputs || null, outputs: o.outputs || null};
      }
      return {financeType: (s.Pricing || {}).financeType, perTrim: out,
              incentives: ((s.Financial || {}).incentives) || null};
    }"""


def scrape(raw_dir: Path, cdp: str = CDP, models=("m3", "my")) -> None:
    from playwright.sync_api import sync_playwright

    raw_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp)
        ctx = browser.contexts[0]
        for m in models:
            page = ctx.new_page()
            try:
                url = f"https://www.tesla.com/{MODELS[m]}/design"
                print(f"[{m}] loading {url}", file=sys.stderr)
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_function("() => window.tesla && window.tesla.DSServices && window.tesla.finplatPrefetch", timeout=60000)
                tesla = page.evaluate("""() => JSON.stringify({ds: window.tesla.DSServices,
                    finplatPrefetch: window.tesla.finplatPrefetch, omsParams: window.tesla.omsParams})""")
                tesla = json.loads(tesla)
                trims = tesla["finplatPrefetch"]["trimCodes"]
                fin = {}
                for t in trims:
                    st, body = page.evaluate(FETCH_JS, f"/configurator/api/v4/get-finplat-lexicon?countryCode=US&modelCode={m}&trimCode={t.replace('$', '%24')}")
                    if st != 200:
                        raise RuntimeError(f"finplat {m} {t}: HTTP {st}")
                    fin.update(json.loads(body))
                print(f"[{m}] {len(trims)} trims, finplat ok", file=sys.stderr)
                # Tesla's own computed payments, for the self-check. Switch tabs, read the store.
                page.wait_for_timeout(2500)
                checks = {}
                for tab, tab_id in (("lease", "finplat.AUTO_LEASE:OPERATIONAL_LEASE:CT_PRIVATE"),
                                    ("loan", "finplat.AUTO_LOAN:LOAN:CT_PRIVATE")):
                    clicked = page.evaluate("id => { const e = document.getElementById(id); if (e) { e.click(); return true } return false }", tab_id)
                    page.wait_for_timeout(2500)
                    checks[tab] = page.evaluate(_store_js()) if clicked else None
                geo = page.evaluate("() => document.body.innerText.match(/\\n([^\\n]+, [A-Z]{2}, \\d{5})\\n/)?.[1] || null")
                (raw_dir / f"{m}.json").write_text(json.dumps({
                    "model": m, "url": url, "scraped_at": dt.datetime.now().isoformat(timespec="seconds"),
                    "delivery_location_shown": geo, "tesla": tesla, "finplat": fin, "page_checks": checks,
                }))
            finally:
                page.close()


# ----------------------------------------------------------------------------- compute (offline)

def bankers_round(x: float) -> int:
    return int(round(x))  # Python's round() is banker's rounding, same as Tesla's config


def loan_payment(principal: float, apr: float, n: int, days_to_first=DAYS_TO_FIRST_PAYMENT) -> float:
    p = principal * (1 + apr * (days_to_first - 30) / 365)
    r = apr / 12
    return p / n if r == 0 else p * r / (1 - (1 + r) ** -n)


def lease_payment(cap_cost: float, residual: float, mf: float, n: int) -> float:
    return (cap_cost - residual) / n + (cap_cost + residual) * mf


def option_price(opt: dict, trim: str) -> float | None:
    """Base price of an option code, after per-trim 'set' rules (e.g. paint free on Performance)."""
    pr = opt.get("pricing") or []
    base = next((x for x in pr if x.get("type") == "base"), None)
    if base is None:
        return opt.get("price")
    val = base["value"]
    for rule in base.get("set_rules") or []:
        if rule.get("target_property") != "price" or rule.get("action") != "set":
            continue
        if rule.get("condition_code") == trim or rule.get("condition_all_codes") == [trim]:
            val = rule["target_value"]
    return val


def fee_amount(lex: dict, name: str, default: float | None = None) -> float | None:
    for r in lex.get("fee_rules") or []:
        for o in r.get("outcome_sets") or []:
            if o.get("name") == name and o.get("amount"):
                return o["amount"]
    return default


def pick_rate(promo: dict, term: int, tier: str, down_pct: float):
    """Tesla picks the row of the credit tier's downPaymentMatrix by down %; promo (subvented)
    rate wins when present."""
    t = (promo.get(str(term)) or {}).get(tier)
    if not t:
        return None, None, None
    rows = t.get("downPaymentMatrix") or []
    row = None
    for r in rows:
        if r["minDownPaymentPercent"] <= down_pct < r["maxDownPaymentPercent"]:
            row = r
    if row is None and rows:
        row = rows[-1]
    std = (row or t).get("interestRate", t.get("interestRate"))
    sub = (row or {}).get("subventedInterestRate")
    return (sub if sub is not None else std), std, t.get("creditRatingDescription")


def _flatten(x):
    if isinstance(x, str):
        yield x
    else:
        for y in x:
            yield from _flatten(y)


def compute(raw_dir: Path, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    trims_rows, option_rows, cash_rows, loan_rows, lease_rows, check_rows, incentive_rows = [], [], [], [], [], [], []
    meta = {}
    for raw_file in sorted(raw_dir.glob("*.json")):
        raw = json.loads(raw_file.read_text())
        m = raw["model"]
        ds = raw["tesla"]["ds"]
        lex = ds[f"Lexicon.{m}"]
        opts = lex["options"]
        model_opt = next(c for c in lex["base_configuration"] if c.startswith("$MDL"))
        model_pricing = {x["type"]: x["value"] for x in opts[model_opt]["pricing"]}
        dest = fee_amount(lex, "Destination Fee", 1390)
        order_fee = model_pricing.get("order_fee", 0)
        acq_fee = fee_amount(lex, "Acquisition Fee")
        disp_fee = fee_amount(lex, "Disposition Fee")
        meta[m] = {"lexicon": lex.get("name"), "effective_date": lex.get("effective_date"),
                   "delivery_location_shown": raw.get("delivery_location_shown"), "scraped_at": raw["scraped_at"],
                   "destination_fee": dest, "order_fee": order_fee, "lease_acquisition_fee": acq_fee,
                   "lease_disposition_fee": disp_fee}
        groups = {}
        for g in lex["groups"]:
            for c in g.get("options") or []:
                groups.setdefault(c, g["code"])
        sku_trims = lex["sku"]["trims"]
        model_name = opts[model_opt].get("name", m)

        # only trims currently offered (the sku lists many retired ones)
        offered = raw["tesla"]["finplatPrefetch"]["trimCodes"]
        for trim in offered:
            sku = sku_trims[trim]
            o = opts.get(trim, {})
            pr = {x["type"]: x["value"] for x in o.get("pricing") or []}
            price = pr.get("base_plus_trim", model_pricing["base"] + pr.get("base", 0))
            spec = o.get("lexicon_specs") or {}
            cfg = sku["configurator"][0]
            trims_rows.append({
                "model": model_name, "trim_code": trim, "trim": o.get("long_name") or o.get("name"), "variant": sku["variant"]["name"],
                "price": price, "range_mi": spec.get("range"), "top_speed_mph": spec.get("topspeed") or spec.get("top_speed"),
                "zero_to_sixty_s": spec.get("acceleration"),
            })
            purchase = price + dest
            cash_rows.append({"model": model_name, "trim_code": trim, "trim": o.get("long_name") or o.get("name"), "vehicle_price": price,
                              "destination_fee": dest, "order_fee": order_fee,
                              "cash_total_before_tax": purchase + order_fee})

            # options available on this trim (base options + every choice in each combination group)
            codes = []
            for x in [cfg.get("base_options", []), cfg.get("combinations", []), cfg.get("optional", []), cfg.get("included", [])]:
                for c in _flatten(x):
                    if c not in codes:
                        codes.append(c)
            for g in ("AUTOPILOT",):  # FSD/EAP are offered on every trim but not listed in the sku
                for c in next((x["options"] for x in lex["groups"] if x["code"] == g), []):
                    if c not in codes and opts.get(c, {}).get("price"):
                        codes.append(c)
            for c in codes:
                if c == trim or c not in opts or c == model_opt:
                    continue
                oc = opts[c]
                option_rows.append({"model": model_name, "trim_code": trim, "trim": o.get("long_name") or o.get("name"), "group": groups.get(c, oc.get("group")),
                                    "code": c, "name": oc.get("name"), "price": option_price(oc, trim),
                                    "standard": c in cfg.get("base_options", [])})

            fp = raw["finplat"].get(trim)
            if not fp:
                continue
            promo = fp.get("promotionInterestRates") or {}
            for p in fp["pricingDetails"]:
                if p["calculationType"] == "LOAN":
                    n = p["term"]
                    for d in LOAN_DOWN_GRID:
                        down = p["defaultDownPayment"] if d == "default" else (d if isinstance(d, int) else round(purchase * d))
                        down_pct = down / purchase * 100
                        tiers = list(promo.get(str(n), {}).keys()) or ["ADVERTISED"]
                        for tier in tiers:
                            apr, std_apr, tier_desc = pick_rate(promo, n, tier, down_pct)
                            if apr is None:
                                apr, std_apr, tier, tier_desc = p["interestRate"], p["interestRate"], "ADVERTISED", "advertised rate"
                            fin_amt = purchase - down
                            raw_pmt = loan_payment(fin_amt, apr, n)
                            loan_rows.append({
                                "model": model_name, "trim_code": trim, "trim": o.get("long_name") or o.get("name"), "term_mo": n,
                                "credit_tier": tier, "credit_desc": tier_desc, "down": down, "down_label": d if isinstance(d, str) else (f"{int(d*100)}%" if isinstance(d, float) else f"${d}"),
                                "apr": apr, "standard_apr": std_apr, "promo": apr != std_apr,
                                "amount_financed": fin_amt, "per_1000_options_monthly": round(loan_payment(1000, apr, n), 2), "monthly": bankers_round(raw_pmt), "monthly_raw": round(raw_pmt, 2),
                                "total_paid": round(down + raw_pmt * n), "total_interest": round(raw_pmt * n - fin_amt),
                                "product": p.get("name"), "lender": p.get("partnerProfileCode"),
                            })
                elif p["calculationType"] == "OPERATIONAL_LEASE":
                    n = p["term"]
                    residual = purchase * p["residualRate"]
                    for d in LEASE_DOWN_GRID:
                        down = p["defaultDownPayment"] if d == "default" else d
                        cap = purchase - down
                        raw_pmt = lease_payment(cap, residual, p["moneyFactor"], n)
                        mo = bankers_round(raw_pmt)
                        total = down + mo * n + (acq_fee or 0) + (disp_fee or 0)
                        lease_rows.append({
                            "model": model_name, "trim_code": trim, "trim": o.get("long_name") or o.get("name"), "term_mo": n,
                            "miles_per_yr": p.get("distanceAllowed"), "down": down, "down_label": d if isinstance(d, str) else f"${d}", "monthly_pre_tax": mo,
                            "monthly_raw": round(raw_pmt, 2), "money_factor": p["moneyFactor"],
                            "per_1000_options_monthly": round(lease_payment(1000, 1000 * p["residualRate"], p["moneyFactor"], n), 2),
                            "apr_equiv": round(p["moneyFactor"] * 2400, 4), "residual_pct": p["residualRate"],
                            "residual_buyout": round(residual) + (p.get("purchaseOptionFee") or 0),
                            "cap_cost": purchase, "acquisition_fee": acq_fee, "disposition_fee": disp_fee,
                            "overage_per_mi": p.get("overageCharge"),
                            "due_at_signing_est_pre_tax": down + mo + (acq_fee or 0),
                            "total_cost_pre_tax": total, "effective_monthly_pre_tax": round(total / n),
                            "product": p.get("name"), "lessor": p.get("partnerProfileCode"),
                        })

        # incentives Tesla lists (state programs etc.). Amounts shown as Tesla encodes them.
        for inc in (ds.get(f"Incentives.{m}.{m}") or {}).get("incentives") or []:
            for item in inc.get("data") or [inc]:
                if not isinstance(item, dict):
                    continue
                incentive_rows.append({
                    "model": model_name, "type": item.get("incentiveType") or inc.get("incentiveType"),
                    "region": item.get("regionCode"), "name": item.get("longName") or item.get("long_name") or item.get("description"),
                    "amount": item.get("amount"), "conditional_amount": json.dumps(item.get("toggle_amount")) if item.get("toggle_amount") else "",
                    "finance_types": ",".join(item.get("financeType") or []) if isinstance(item.get("financeType"), list) else item.get("financeType"),
                    "point_of_sale": item.get("isPOS"),
                })

        # self-check: Tesla's own default monthly per trim (its calculator, read from the page store)
        # vs ours for the same defaults: default down, Excellent credit, lowest mileage for leases.
        for tab, chk in (raw.get("page_checks") or {}).items():
            for trim, v in ((chk or {}).get("perTrim") or {}).items():
                summ = v.get("summary") or {}
                tesla_mo, n = summ.get("monthlyPayment"), summ.get("termLength")
                if tesla_mo is None or not trim.startswith("$"):
                    continue
                if tab == "loan":
                    mine = [r for r in loan_rows if r["trim_code"] == trim and r["term_mo"] == n
                            and r["down_label"] == "default" and r["credit_tier"] in ("EXCELLENT", "ADVERTISED")]
                else:
                    mine = sorted((r for r in lease_rows if r["trim_code"] == trim and r["term_mo"] == n and r["down_label"] == "default"),
                                  key=lambda r: r["miles_per_yr"])
                ours = mine[0] if mine else None
                if ours is None and tab == "lease" and not any(r["trim_code"] == trim for r in lease_rows):
                    # no lease product for this trim (e.g. Model Y L): Tesla hides it on the lease tab,
                    # and the store keeps a leftover number for it. Not a mismatch.
                    check_rows.append({"model": model_name, "trim_code": trim, "type": tab, "term": n,
                                       "tesla_purchase_price": summ.get("purchasePrice"), "tesla_monthly": tesla_mo,
                                       "ours_monthly": None, "ok": "n/a (no lease offered)"})
                    continue
                check_rows.append({"model": model_name, "trim_code": trim, "type": tab, "term": n,
                                   "tesla_purchase_price": summ.get("purchasePrice"), "tesla_monthly": tesla_mo,
                                   "ours_monthly": ours and (ours["monthly"] if tab == "loan" else ours["monthly_pre_tax"]),
                                   "ok": bool(ours) and (ours["monthly"] if tab == "loan" else ours["monthly_pre_tax"]) == tesla_mo})

    def write(name, rows):
        if not rows:
            return
        with open(out_dir / name, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    write("trims.csv", trims_rows)
    write("options.csv", option_rows)
    write("cash.csv", cash_rows)
    write("loan.csv", loan_rows)
    write("lease.csv", lease_rows)
    write("incentives.csv", incentive_rows)
    write("self_check.csv", check_rows)
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=2))
    write_summary(out_dir, meta, trims_rows, cash_rows, loan_rows, lease_rows, check_rows, option_rows)
    return {"trims": len(trims_rows), "options": len(option_rows), "loan": len(loan_rows), "lease": len(lease_rows),
            "checks_ok": sum(r["ok"] is True for r in check_rows), "checks": len(check_rows)}


def write_summary(out_dir, meta, trims, cash, loans, leases, checks, options):
    L = [f"# Tesla Model 3 / Model Y pricing — {dt.date.today().isoformat()}", ""]
    for m, x in meta.items():
        L.append(f"- {m}: price book `{x['lexicon']}` (effective {x['effective_date'][:10]}), "
                 f"location shown: {x['delivery_location_shown']}; destination ${x['destination_fee']:,}, order fee ${x['order_fee']}, "
                 f"lease acquisition ${x['lease_acquisition_fee']}, disposition ${x['lease_disposition_fee']}")
    L += ["", "Prices exclude sales tax, registration and doc fees. Payments are for the base config of each trim "
          "(standard paint/wheels/interior), excellent credit unless noted.", ""]
    L += ["## Cash", "", "| Model | Trim | Vehicle | + dest + order fee |", "|---|---|---:|---:|"]
    for c in cash:
        L.append(f"| {c['model']} | {c['trim']} ({c['trim_code']}) | ${c['vehicle_price']:,} | ${c['cash_total_before_tax']:,} |")
    L += ["", "## Loan (Excellent 720+, Tesla default down)", "", "| Model | Trim | Term | APR | Down | Monthly | Total interest |", "|---|---|---:|---:|---:|---:|---:|"]
    for r in loans:
        if r["down_label"] == "default" and r["credit_tier"] in ("EXCELLENT", "ADVERTISED"):
            L.append(f"| {r['model']} | {r['trim']} | {r['term_mo']} | {r['apr']*100:.2f}%{' promo' if r['promo'] else ''} | ${r['down']:,} | ${r['monthly']:,} | ${r['total_interest']:,} |")
    L += ["", "## Lease (pre-tax)", "", "| Model | Trim | Term | Mi/yr | Down | Monthly | MF (APR) | Residual | Total cost | Effective /mo |", "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in leases:
        L.append(f"| {r['model']} | {r['trim']} | {r['term_mo']} | {r['miles_per_yr']:,} | ${r['down']:,} | ${r['monthly_pre_tax']:,} | {r['money_factor']} ({r['apr_equiv']:.2f}%) | {r['residual_pct']*100:.0f}% (${r['residual_buyout']:,}) | ${r['total_cost_pre_tax']:,} | ${r['effective_monthly_pre_tax']:,} |")
    L += ["", "## Paid options", "", "| Model | Trim | Option | Price |", "|---|---|---|---:|"]
    for o in options:
        if o["price"]:
            L.append(f"| {o['model']} | {o['trim']} | {o['name']} ({o['code']}) | ${o['price']:,} |")
    ok = sum(r["ok"] is True for r in checks)
    na = sum(isinstance(r["ok"], str) for r in checks)
    L += ["", f"## Self-check vs Tesla's own calculator: {ok}/{len(checks) - na} match ({na} n/a)", ""]
    for r in checks:
        L.append(f"- {r['model']} {r['trim_code']} {r['type']} {r['term']}mo (purchase ${r['tesla_purchase_price']:,}): Tesla ${r['tesla_monthly']}, ours ${r['ours_monthly']} {'OK' if r['ok'] is True else (r['ok'] or 'MISMATCH')}")
    (out_dir / "summary.md").write_text("\n".join(L) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=HERE / "data" / dt.date.today().isoformat())
    ap.add_argument("--offline", type=Path, help="recompute from an existing data/<date> dir (uses its raw/)")
    ap.add_argument("--cdp", default=CDP)
    ap.add_argument("--models", default="m3,my")
    a = ap.parse_args()
    out = a.offline or a.out
    if not a.offline:
        scrape(out / "raw", a.cdp, a.models.split(","))
    print(json.dumps(compute(out / "raw", out)))
    print(out / "summary.md")


if __name__ == "__main__":
    main()
