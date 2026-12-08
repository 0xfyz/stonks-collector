"""Stormwind Stonks collector: download the current WoW Forever auction prices into the archive.

Usage:
  python collector/fetch.py                        EU, commodities and gear
  python collector/fetch.py --region ALL           every region (hourly run)
  python collector/fetch.py --region ALL --no-gear commodities only (quick test)
--region takes ALL, one region or a comma list. ALL means the "regions" of config.json, else every
region in markets.json. --gear and --gear-regions LIST (from older tray apps) are still accepted
and do nothing: gear is always fetched.

Needs BNET_CLIENT_ID and BNET_CLIENT_SECRET in the environment.
Writes, per region (all UTC), under the archive (default data/archive, see settings.py):
  hours/<REGION>/<date>T<hour>.json.gz          commodities: lowest price and quantity per item
  ladders/<REGION>/<date>T<hour>.json.gz        commodities: price ladder per item
  hours/<REGION>/gear/<date>T<hour>.json.gz     gear: lowest price and quantity per item
  ladders/<REGION>/gear/<date>T<hour>.json.gz   gear: price ladder per item
  days/<REGION>/<date>.json.gz                  gear: the day's newest snapshot (same content as
                                                that hour's gear file; kept for older readers)
Older archives also have ladders/<REGION>/gear/<date>.json.gz (one gear ladder a day, until
2026-12-07). Commodities and gear are saved separately: one failing never stops the other.

Every file is kept forever. Nothing in the archive is ever deleted.

A rerun in the same hour (or day) keeps the earlier data for markets that fail
this time. Before the day file is replaced, its snapshot is copied to hours/<REGION>/gear/ when
that hour has no gear file yet, so no gear snapshot is ever lost. When nothing downloads for a
region, nothing is written for it and the last line names it ("Failed regions: KR"). The exit
code is 1 only when no region downloaded anything.

Market check: each run compares the snapshot with your own recent prices in
PriceChart's SavedVariables (read-only). Each file is read once, only the
fetched market keys are checked, at most 5000 items per market and 30 seconds
in total. Default files: the WoW Forever install's WTF/Account/*/SavedVariables/PriceChart.lua.
--savedvars PATH ... checks other files instead; --savedvars with no paths skips the check.
"""
import argparse
import base64
import glob
import gzip
import io
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import settings

MARKETS_FILE = os.path.join(HERE, "markets.json")
LOWBALL_FACTOR = 3
LOWBALL_WINDOW = 5
VERIFY_AGE = 12 * 3600
VERIFY_OK = 0.5
VERIFY_BAD = 0.2
VERIFY_MAX_ITEMS = 5000
VERIFY_SECONDS = 30
SAVEDVARS_GLOB = r"C:\Program Files (x86)\World of Warcraft\_forever_\WTF\Account\*\SavedVariables\PriceChart.lua"


def lowest_price(listings):
    if not listings:
        return None
    rows = sorted(listings)
    total = sum(q for _, q in rows)
    for i, (price, _) in enumerate(rows):
        nxt = [p for p, _ in rows[i + 1:i + 1 + LOWBALL_WINDOW]]
        if nxt:
            nxt.sort()
            ref = nxt[len(nxt) // 2]
            if price * LOWBALL_FACTOR < ref:
                continue
        return price, total
    return rows[-1][0], total


def ladder(listings):
    """(unit price, quantity) listings as a flat [price, quantity, ...] list, one level per price, cheapest first."""
    levels = {}
    for price, qty in listings:
        levels[price] = levels.get(price, 0) + qty
    return [x for price in sorted(levels) for x in (price, levels[price])]


def _group(rows, unit_of):
    by_item = {}
    for row in rows or []:
        unit = unit_of(row)
        if unit is None or unit <= 0:
            continue
        by_item.setdefault(row["item"]["id"], []).append((unit, row.get("quantity", 1) or 1))
    return by_item


def _market(rows, unit_of):
    summary, ladders = {}, {}
    for item_id, listings in _group(rows, unit_of).items():
        got = lowest_price(listings)
        if got:
            summary[item_id] = got
            ladders[str(item_id)] = ladder(listings)
    return summary, ladders


def _commodity_unit(row):
    return row.get("unit_price")


def _gear_unit(row):
    buyout = row.get("buyout")
    if not buyout:
        return None
    return round(buyout / (row.get("quantity", 1) or 1))


def summarize_commodities(rows):
    return _market(rows, _commodity_unit)[0]


def summarize_gear(rows):
    return _market(rows, _gear_unit)[0]


def ladder_commodities(rows):
    return _market(rows, _commodity_unit)[1]


def ladder_gear(rows):
    return _market(rows, _gear_unit)[1]


def _write(path, now, markets):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump({"t": now, "markets": markets}, f, separators=(",", ":"))
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _previous(path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            markets = json.load(f)["markets"]
        return markets if isinstance(markets, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _encode_market(summary):
    return {str(k): [p, q] for k, (p, q) in summary.items()}


def _save(path, now, fresh, keys, warn, what="data"):
    if not fresh:
        return False
    previous = _previous(path)
    kept = sorted(k for k in previous if k in keys and k not in fresh)
    markets = dict(fresh)
    for key in kept:
        markets[key] = previous[key]
    if kept:
        warn(f"kept the earlier {what} in {os.path.basename(path)} for {', '.join(kept)}")
    _write(path, now, markets)
    return True


Saved = namedtuple("Saved", "hour gear day")
Paths = namedtuple("Paths", "hour gear day ladder gear_ladder")


def snapshot_paths(root, region, now):
    stamp = datetime.fromtimestamp(now, timezone.utc)
    hour, day = stamp.strftime("%Y-%m-%dT%H") + ".json.gz", stamp.strftime("%Y-%m-%d") + ".json.gz"
    return Paths(os.path.join(root, "hours", region, hour), os.path.join(root, "hours", region, "gear", hour),
                 os.path.join(root, "days", region, day), os.path.join(root, "ladders", region, hour),
                 os.path.join(root, "ladders", region, "gear", hour))


def ladder_paths(root, region, now):
    """(commodity ladder, gear ladder) of the UTC hour of now."""
    paths = snapshot_paths(root, region, now)
    return paths.ladder, paths.gear_ladder


def keep_day_snapshot(day_path, gear_folder, warn):
    """Copy the day file into gear_folder as its hour's gear file when that hour has none yet.

    The day file is replaced every hour; this keeps a snapshot that exists nowhere else (a day file
    from the once-a-day gear runs) before that happens."""
    try:
        with gzip.open(day_path, "rt", encoding="utf-8") as f:
            t = int(json.load(f)["t"])
    except FileNotFoundError:
        return None
    except (OSError, EOFError, ValueError, KeyError, TypeError) as e:
        warn(f"could not read {os.path.basename(day_path)} to keep it: {e}")
        return None
    target = os.path.join(gear_folder, datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H") + ".json.gz")
    if os.path.exists(target):
        return None
    os.makedirs(gear_folder, exist_ok=True)
    tmp = f"{target}.{os.getpid()}.tmp"
    try:
        shutil.copyfile(day_path, tmp)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return target


def run_snapshot(region, config, getter, root, gear, now, warn, log=print):
    base = f"/data/wow/ruleset/{config['ruleset']}/auctions"
    commodities, items, commodity_ladders, item_ladders = {}, {}, {}, {}
    for key, market in config["markets"].items():
        house = market["house"]
        started = time.time()
        line = f"  {key:22}"
        try:
            summary, ladders = _market(getter(f"{base}/{house}/commodities").get("auctions"), _commodity_unit)
            commodities[key], commodity_ladders[key] = _encode_market(summary), ladders
            line += f" {len(commodities[key]):6} commodities"
        except Exception as e:
            warn(f"{key} (house {house}) commodities skipped: {e}")
            line += "  commodities failed"
        if gear:
            try:
                summary, ladders = _market(getter(f"{base}/{house}").get("auctions"), _gear_unit)
                items[key], item_ladders[key] = _encode_market(summary), ladders
                line += f" {len(items[key]):6} other items"
            except Exception as e:
                warn(f"{key} (house {house}) other items skipped: {e}")
                line += "  other items failed"
        log(line + f"  {time.time() - started:.1f}s")
    keys = set(config["markets"])
    paths = snapshot_paths(root, region, now)
    wrote_hour = _save(paths.hour, now, commodities, keys, warn)
    _save(paths.ladder, now, commodity_ladders, keys, warn, "ladders")
    wrote_gear = wrote_day = False
    if gear and items:
        wrote_gear = _save(paths.gear, now, items, keys, warn)
        _save(paths.gear_ladder, now, item_ladders, keys, warn, "ladders")
        keep_day_snapshot(paths.day, os.path.dirname(paths.gear), warn)
        wrote_day = _save(paths.day, now, items, keys, lambda w: None)
    return Saved(paths.hour if wrote_hour else None, paths.gear if wrote_gear else None,
                 paths.day if wrote_day else None)


class Api:
    def __init__(self, config):
        cid = os.environ.get("BNET_CLIENT_ID")
        secret = os.environ.get("BNET_CLIENT_SECRET")
        if not cid or not secret:
            sys.exit("BNET_CLIENT_ID and BNET_CLIENT_SECRET must be set.")
        self._auth = "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode()
        self.config = config
        self.token = None

    def _token(self):
        req = urllib.request.Request("https://oauth.battle.net/token", data=b"grant_type=client_credentials",
                                     headers={"Authorization": self._auth})
        with urllib.request.urlopen(req, timeout=30) as resp:
            self.token = json.load(resp)["access_token"]

    def get(self, path):
        last = None
        for attempt in range(2):
            if not self.token:
                self._token()
            url = f"https://{self.config['host']}{path}?" + urllib.parse.urlencode({"namespace": self.config["namespace"]})
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.token, "Accept-Encoding": "gzip"})
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    return json.loads(raw)
            except urllib.error.HTTPError as e:
                last = e
                if e.code == 401:
                    self.token = None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = e
            time.sleep(2)
        raise last


_ITEM = re.compile(r"\[(\d+)\] = \{([^{}]*)\},?\s*")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def saved_prices(text, market_key, now, max_items=VERIFY_MAX_ITEMS, deadline=None):
    """Recent last prices of one market from a SavedVariables text, read up to max_items items."""
    realms = text.find('["realms"] = {')
    start = text.find(f'["{market_key}"] = {{', realms) if realms >= 0 else -1
    if start < 0:
        return {}
    pos = text.index("{", start) + 1
    while pos < len(text) and text[pos].isspace():
        pos += 1
    prices = {}
    for _ in range(max_items):
        m = _ITEM.match(text, pos)
        if not m:
            break
        pos = m.end()
        nums = _NUMBER.findall(m.group(2))
        if len(nums) >= 3 and len(nums) % 3 == 0:
            t, p = float(nums[-3]), float(nums[-2])
            if now - t < VERIFY_AGE:
                prices[int(m.group(1))] = p
        if deadline is not None and time.time() > deadline:
            break
    return prices


def read_savedvars(paths, warn):
    texts = []
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                texts.append(f.read())
        except OSError as e:
            warn(f"could not read {path}: {e}")
    return texts


def verify(region, config, snapshot_path, texts, now, warn, deadline=None):
    with gzip.open(snapshot_path, "rt", encoding="utf-8") as f:
        snap = json.load(f)["markets"]
    deadline = deadline or time.time() + VERIFY_SECONDS
    changed = False
    for text in texts:
        if time.time() > deadline:
            break
        for key, market in config["markets"].items():
            if key not in snap or time.time() > deadline:
                continue
            mine = saved_prices(text, key, now, deadline=deadline)
            common = [i for i in mine if str(i) in snap[key]]
            if len(common) < 50:
                continue
            ok = sum(1 for i in common if abs(snap[key][str(i)][0] - mine[i]) <= 0.02 * mine[i] + 1)
            share = ok / len(common)
            print(f"  check {key}: {ok}/{len(common)} of your recent prices match ({share:.0%})")
            if share >= VERIFY_OK and not market.get("verified"):
                market["verified"] = True
                changed = True
                print(f"  {key} is now verified.")
            elif share < VERIFY_BAD and market.get("verified"):
                warn(f"{key} no longer matches your own prices. Check house {market['house']} in markets.json.")
    return changed


def region_list(value, known, config=None):
    """--region value: ALL, one region or a comma list. Returns regions in markets.json order."""
    names = [r.strip().upper() for r in (value or "").split(",") if r.strip()]
    if "ALL" in names:
        return settings.regions(known, config=config)
    unknown = [r for r in names if r not in known]
    if unknown:
        sys.exit(f"Unknown region {', '.join(unknown)}. Known: {', '.join(known)} or ALL.")
    return [r for r in known if r in names]


def main(argv=None, api_factory=None, config=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--region", default="EU")
    ap.add_argument("--no-gear", action="store_true", help="commodities only (gear is fetched by default)")
    ap.add_argument("--gear", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--gear-regions", help=argparse.SUPPRESS)
    ap.add_argument("--root", help="archive folder (default: STONKS_ARCHIVE, config.json, else data/archive)")
    ap.add_argument("--savedvars", nargs="*")
    args = ap.parse_args(argv)
    api_factory = api_factory or Api
    config = settings.load() if config is None else config
    root = args.root or settings.archive_root(config=config)

    with open(MARKETS_FILE, encoding="utf-8") as f:
        all_config = json.load(f)
    regions = region_list(args.region, list(all_config), config)
    if not regions:
        sys.exit("No region given.")
    gear = not args.no_gear
    savedvars = args.savedvars if args.savedvars is not None else glob.glob(SAVEDVARS_GLOB)
    texts = None
    deadline = None
    saved = 0
    failed = []
    changed = False
    for region in regions:
        config_region = all_config[region]
        api = api_factory(config_region)
        warnings = []
        now = int(time.time())
        started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"{started} Fetching {region} {'commodities and gear' if gear else 'commodities'}", flush=True)
        result = run_snapshot(region, config_region, api.get, root, gear, now, warnings.append,
                              log=lambda line: print(line, flush=True))
        if result.hour is None and result.gear is None:
            for w in warnings:
                print("WARNING:", w)
            print(f"Nothing downloaded for {region} (network or Battle.net API down?). The last good snapshot is untouched.")
            failed.append(region)
            continue
        saved += 1
        if result.hour is None:
            for w in warnings:
                print("WARNING:", w)
            print(f"No commodities for {region} this hour (network or Battle.net API?). Gear saved: {result.gear}", flush=True)
            continue
        if texts is None:
            texts = read_savedvars(savedvars, warnings.append)
            deadline = time.time() + VERIFY_SECONDS
        if verify(region, config_region, result.hour, texts, now, warnings.append, deadline):
            changed = True
        for w in warnings:
            print("WARNING:", w)
        print(f"Saved {result.hour}", flush=True)
        if result.gear:
            print(f"Saved {result.gear}", flush=True)
        elif gear:
            print(f"No gear for {region} this hour (network or Battle.net API?). Commodities saved.", flush=True)
    if failed:
        print(f"Failed regions: {', '.join(failed)}", flush=True)
    if changed:
        tmp = f"{MARKETS_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(all_config, f, indent=2)
            f.write("\n")
        os.replace(tmp, MARKETS_FILE)
    return 0 if saved else 1


if __name__ == "__main__":
    sys.exit(main())
