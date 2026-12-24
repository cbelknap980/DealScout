#!/usr/bin/env python3
"""ds.py: the only way Deal Scout's collectors read and change the data repo.

The data lives in the private repo cbelknap980/dealscout-data as plain JSON files.
Two collectors (cloud and PC) and the page all write to it. To keep them from
overwriting each other, collectors never edit the JSON by hand. Every change goes
through a command here, which (1) applies it to the local files and (2) records it
in .ds-ops.jsonl. `ds.py commit` pushes; if someone else pushed first, it resets
to their newest copy, replays the recorded changes on top, and pushes again.

Python 3 standard library only. Run from the folder that holds both clones
(DealScout/ and dealscout-data/), or pass --data PATH.

Commands (run `ds.py help` for the list):
  summary                          searches, sites, pending work, last runs
  listings <searchId> [filters]    one line per listing
  get <id>                         one listing as JSON (status included)
  score <searchId>                 market price and every deal-priced listing; READY TO EMAIL marks the ones an
                                   email may include, ROW names the list row they matched (v2.13), BOOT is the
                                   boot & binding check line for the email (v2.18)
  queue <searchId> refresh [--for cloud|pc]   what to re-open this run, in order, capped
  queue <searchId> photos          what needs a photo check or price re-confirm, best deal first
  queue <searchId> years           (v2.19, PC) open ski listings whose year nothing gives yet: estimate it from the photos
  queue <searchId> watched         (v2.12) Cameron's watched listings whose price dropped, hit his target or went away
  queue <searchId> offers          (v2.12) Close listings near you for the weekly worth-an-offer email, and whether it is due
  zip <zip> | city "<City, ST>"    coordinates; dist <lat> <lng> [--zip Z] miles
  upsert '<json>' | upsert -       add or update listings (object or array)
  check <id> '<json>'              set a listing's legitimacy check
  gone <id> ["note"]               mark a listing sold or expired
  graphics [<listing id> | "<model>"]   (v2.17) the year guide: which topsheet graphic goes with which model year, with
                                   product photos to compare an ad's photos against (ski-graphics.json)
  signs [<site>]                   (v2.12.1) each site's live and gone signs for the LIVE TEST: every upsert of an ad
                                   you opened (lastChecked or verified true) carries "live", the control you saw
  alerted <id> [iso]               record that a deal email went out (refused unless ds score shows it READY, v2.13)
  alerted <id> --check             before sending: say whether the alert would be accepted; changes nothing
  watchsent <id> [<id> ...]        (v2.12) record that a watched listing's update went out in an email
  route <cloud|pc> <site> '<json>' write your own connection route for a site
  site <id> '<json>'               add or update a site's facts (not routes)
  search <id> '<json>'             update a search's fields (collectors never change active, everyDays, activeSince, runRequest)
  due [--for cloud|pc] [--json]    which searches this run works on: on, and due by their frequency
  run '<json>'                     add a run record (only for a search that is due this run)
  beat [worked|nothing-due|skipped] ["note"]  this collector's check-in for the page, at the end of EVERY run
                                   (v2.8), even one with nothing due; commit after it
  starts [--json]                  (v2.16) which collectors an open Run now request should start right now, and why not
  started pc <ok|failed> ["reason"]  (v2.16, cloud collector or chat) what came of starting the PC run ds starts asked for
  runnow [<searchId> ...]          (v2.16.1, chat only) Cameron wrote "run now": same as tapping Run now on each search
                                   that is on (or the ones named); then prints which collectors to start
  unpaste <id>                     drop a pasted link once its listing is stored
  specs [<searchId>]               fill listing specs from titles (kinds with a title parser, e.g. skis)
  prices                           the fair-price table (v2.9): its list version and table check (v2.13), each table
                                   search's rows, deal-at prices, model checks and queries
  prices import <csv> [--dry] [--allow-older]   build chats only: show what changes (versions, models, stored
                                   listings), then replace the table from Cameron's CSV, re-price every listing and
                                   rewrite the table searches' keyword labels
  prices stamp                     re-price every listing of a table search from the table as it stands
  boot                             (v2.18) Cameron's boot and the binding table (rules.json bootCheck), then check every
                                   ski listing against them again (bootFit) and count the results
  match "<title>" [--year Y] [--length L] [--json] | match -   dry run: which table search and row a title lands in
                                   (- reads one title per line); changes nothing
  commit "<message>"               push everything recorded since the last commit
"""
import json, math, os, re, subprocess, sys, time, unicodedata
from datetime import datetime, timedelta, timezone

OPS = ".ds-ops.jsonl"
HEART = "heartbeat.json"  # v2.8: each collector's last check-in, so the page shows the runs are still going
BEAT_RESULTS = ("worked", "nothing-due", "skipped", "running")
REPLAY = ".ds-replay"  # present only while commit is replaying; if a run dies there, the next commit starts over
FAIR = "fair-prices.json"  # v2.9: Cameron's fair-price table, one row per model and model-year group; build chats write it
GRAPHICS = "ski-graphics.json"  # v2.17: which topsheet graphic goes with which model year; build chats write it
COLLECTOR = os.environ.get("DS_COLLECTOR", "")  # "cloud" or "pc"
HERE = os.path.dirname(os.path.abspath(__file__))


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(iso):
    try:
        return datetime.strptime(str(iso)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def die(msg, code=2):
    print("ds.py: " + msg, file=sys.stderr)
    sys.exit(code)


# ---------------------------------------------------------------- files
def find_data(argv):
    if "--data" in argv:
        i = argv.index("--data")
        p = argv[i + 1]
        del argv[i:i + 2]
        return os.path.abspath(p)
    for p in (os.environ.get("DS_DATA"), "dealscout-data", "../dealscout-data",
              os.path.join(HERE, "..", "..", "dealscout-data")):
        if p and os.path.isfile(os.path.join(p, "rules.json")):
            return os.path.abspath(p)
    die("can't find the dealscout-data clone; pass --data PATH")


class Store:
    def __init__(self, root):
        self.root = root
        self._cache = {}

    def path(self, rel):
        return os.path.join(self.root, rel)

    def read(self, rel, default=None):
        if rel in self._cache:
            return self._cache[rel]
        p = self.path(rel)
        if not os.path.exists(p):
            val = default
        else:
            with open(p, encoding="utf-8") as f:
                val = json.load(f)
        self._cache[rel] = val
        return val

    def write(self, rel, obj):
        self._cache[rel] = obj
        p = self.path(rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=1, sort_keys=True, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, p)

    def reset_cache(self):
        self._cache = {}

    # convenience
    def rules(self):
        return self.read("rules.json", {})

    def searches(self):
        return self.read("searches.json", {})

    def sites(self):
        return self.read("sites.json", {})

    def status(self):
        return self.read("status.json", {})

    def pasted(self):
        return self.read("pasted.json", {})

    def runs(self):
        return self.read("runs.json", [])

    def heartbeat(self):
        hb = self.read(HEART, {})
        return hb if isinstance(hb, dict) else {}

    def fair(self):
        t = self.read(FAIR, {})
        return t if isinstance(t, dict) else {}

    def graphics(self):
        t = self.read(GRAPHICS, {})
        return [m for m in ((t if isinstance(t, dict) else {}).get("models") or []) if isinstance(m, dict) and m.get("ski")]

    def listing_files(self):
        d = self.path("listings")
        if not os.path.isdir(d):
            return []
        return sorted("listings/" + f for f in os.listdir(d) if f.endswith(".json"))

    def all_listings(self):
        """id -> listing (with id, searchId, status overlay)."""
        out = {}
        st = self.status()
        for rel in self.listing_files():
            for lid, l in (self.read(rel, {}) or {}).items():
                x = dict(l)
                x["id"] = lid
                x["status"] = (st.get(lid) or {}).get("status") or "new"
                out[lid] = x
        return out

    def find(self, lid):
        for rel in self.listing_files():
            m = self.read(rel, {}) or {}
            if lid in m:
                return rel, m
        return None, None


# ---------------------------------------------------------------- geo
_GEO = None


def geo():
    global _GEO
    if _GEO is None:
        for p in (os.path.join(HERE, "..", "geo.json"), os.path.join(HERE, "geo.json")):
            if os.path.exists(p):
                with open(p) as f:
                    _GEO = json.load(f)
                break
        else:
            _GEO = {"z": {}, "c": {}}
    return _GEO


def zip_coords(z):
    z = str(z or "")
    return geo()["z"].get(z) if re.fullmatch(r"\d{5}", z) else None


def city_alias(city):
    """"St. Paul" and "Saint Paul" are one town; geo.json has most in the long form and a few as "st james"
    (same lookups as coordsFor() in index.html)."""
    for a, b in ((r"^st\.?\s+", "saint "), (r"^ste\.?\s+", "sainte "), (r"^ft\.?\s+", "fort "), (r"^mt\.?\s+", "mount ")):
        city = re.sub(a, b, city)
    return city


def city_coords(loc):
    m = re.match(r"^\s*([^,]+?),\s*([A-Za-z]{2})\b", str(loc or ""))
    if not m:
        return None
    city, st = re.sub(r"\s+", " ", m.group(1).strip().lower()), "|" + m.group(2).upper()
    c = geo()["c"]
    return c.get(city + st) or c.get(city.replace(".", "") + st) or c.get(city_alias(city) + st)


def coords_for(l):
    if isinstance(l.get("lat"), (int, float)) and isinstance(l.get("lng"), (int, float)):
        return [l["lat"], l["lng"]]
    zm = re.search(r"\d{5}", str(l.get("zip") or "")) or re.search(r"\b(\d{5})\b", str(l.get("location") or ""))
    if zm:
        c = zip_coords(zm.group(0))
        if c:
            return c
    return city_coords(l.get("location"))


def miles_between(a, b):
    if not a or not b:
        return None
    R = 3958.8
    rad = math.radians
    dla, dlo = rad(b[0] - a[0]), rad(b[1] - a[1])
    h = math.sin(dla / 2) ** 2 + math.cos(rad(a[0])) * math.cos(rad(b[0])) * math.sin(dlo / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


# ---------------------------------------------------------------- scoring (mirrors score() in index.html)
def num(x):
    try:
        if x is None or x == "":
            return None
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def hours_since(iso):
    try:
        t = datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds() / 3600
    except Exception:
        return float("inf")


def branded(l, words):
    if l.get("titleStatus"):
        return not re.fullmatch(r"clean", str(l["titleStatus"]), re.I)
    pat = r"\b(" + "|".join(re.escape(str(w)) for w in words) + r")\b"
    return bool(re.search(pat, str(l.get("title") or ""), re.I))


# ---------------------------------------------------------------- item kinds (v2.6, rules v1.7; mirrors kindOf() in index.html)
# rules.json "kinds" defines each kind of item a search can be: the specs recorded on its listings, which of them
# a search can limit (search.specLimits) and the page can filter, its default pricing, whether local pickup ranks
# first (nearFirst) and a shipping estimate for ship-in listings with no shipping price (shipEstimate).
KINDS = {}


def set_kinds(rules):
    global KINDS
    KINDS = (rules or {}).get("kinds") or {}


def kind_key(s):
    k = (s or {}).get("kind")
    if k in KINDS:
        return k
    c = str((s or {}).get("category") or "").lower().strip()
    for key, v in KINDS.items():
        for x in v.get("categories") or []:
            if c and re.search(r"(?<![a-z0-9])" + re.escape(str(x).lower()) + r"(?![a-z0-9])", c):
                return key
    return "other"


def kind_of(s):
    return KINDS.get(kind_key(s)) or {}


def fold(x):
    """Lowercase with accents dropped: Völkl -> volkl."""
    return unicodedata.normalize("NFKD", str(x or "")).encode("ascii", "ignore").decode().lower()


def words_of(x):
    """Words for model matching, with letters and digits counted apart: "108Ti" -> ["108", "ti"]."""
    t = re.sub(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", " ", fold(x))
    return re.findall(r"[a-z0-9]+", t)


def model_match(l, s):
    """True when the search names no models or every word of one named model is in the listing's title or specs."""
    want = [m for m in ((s or {}).get("models") or []) if str(m).strip()]
    if not want:
        return True
    sp = l.get("specs") or {}
    have = set(words_of(l.get("title")) + words_of(sp.get("brand")) + words_of(sp.get("model")))
    return any(all(w in have for w in words_of(m)) for m in want)


def spec_outside(l, s):
    """The spec limits (search.specLimits) and named models a listing is outside. Unknown specs never count."""
    kd = kind_of(s)
    out = []
    sp = l.get("specs") or {}
    lim = (s or {}).get("specLimits") or {}
    can = set(kd.get("limits") or [])
    for d in kd.get("specs") or []:
        k = d.get("key")
        L = lim.get(k)
        if k not in can or L in (None, {}, []):
            continue
        if d.get("type") == "number" and isinstance(L, dict):
            v, lo, hi = num(sp.get(k)), num(L.get("min")), num(L.get("max"))
            if lo is not None and hi is not None and lo > hi:
                lo, hi = hi, lo
            if v is not None and ((lo is not None and v < lo) or (hi is not None and v > hi)):
                out.append(k)
        elif d.get("type") in ("choice", "flag") and isinstance(L, list):
            v = sp.get(k)
            if d.get("type") == "flag":
                v = "yes" if v is True else "no"
            if v is not None and v not in L:
                out.append(k)
    want = [m for m in ((s or {}).get("models") or []) if str(m).strip()]
    if kd.get("models") and want:
        if sp.get("model"):
            if not model_match(l, s):
                out.append("model")
        elif sp.get("brand"):
            # Model not stated: a brand none of the named models carry still rules it out.
            bw = set(words_of(sp["brand"]))
            if not any(bw <= set(words_of(m)) for m in want):
                out.append("model")
    # v2.9: in a table search (search.priceList) the fair-price table's rows are the named models. ds.py stamps
    # refRow "none" on a listing that fits no row (a sibling model, a rental build, a length or year not on the table).
    if (s or {}).get("priceList") and l.get("refRow") == "none":
        out.append("row")
    return out


# --- ski specs from a title written as "<Brand> <Model> <length> cm + <binding>" (vocabulary in rules kinds.skis.parse)
LEN_RE = re.compile(r"(?<![\d.])(\d{2,3})\s*cm\b", re.I)
ACCESSORY = re.compile(r"^(?:and\s+)?(?:\w+\s+)?(?:poles?|skins?|boots?|helmet|goggles|bag|leashes|straps|pack|package)\b", re.I)
GENERIC_SKI = re.compile(r"\b(?:skis?|pair|vintage|used|new|nos|brand new|like new|women'?s|womens|men'?s|mens|unisex|twin[- ]tip|"
                         r"all[- ]mountain|downhill|alpine|carving|racing|mogul|powder|freeride|freestyle|touring|backcountry|telemark|"
                         r"cross[- ]country|xc|nordic|waxless|woodcore|wood|rock|demo|mounted|junior|kids|package|set|at)\b", re.I)
GENERIC_BIND = re.compile(r"\b(?:bindings?|demo|adjustable|integrated|system|vintage|alpine|at|touring|tech|frame|brand new|new|matched|"
                          r"loose|rental|older|used|old|race|racing|plates?|on)\b", re.I)


def _word(text, w):
    return re.search(r"(?<![a-z0-9])" + re.escape(fold(w)) + r"(?![a-z0-9])", text) is not None


def derive_ski_specs(title, note, cfg):
    t = re.sub(r"\s+", " ", str(title or "")).strip()
    out = {}
    m = next((x for x in LEN_RE.finditer(t) if 80 <= int(x.group(1)) <= 230), None)
    if m:
        out["lengthCm"] = int(m.group(1))
    parts = re.split(r"\s\+\s|\s+with\s+|\s+w/\s*", t, maxsplit=1, flags=re.I)
    ski, bind = parts[0], (parts[1] if len(parts) > 1 else "")
    # brand: at the start (after years and words like vintage), else anywhere for names that aren't common words
    low = fold(ski)
    lead = low
    while True:
        nxt = re.sub(r"^(?:\(?(?:19|20)\d{2}(?:[/-]\d{2,4})?\)?|'\d{2}(?:/'?\d{2})?|vintage|new|used|nos|brand new|like new|women'?s|"
                     r"womens|men'?s|mens|pair of|a pair of|demo)[\s,:-]+", "", lead)
        if nxt == lead:
            break
        lead = nxt
    names = [(fold(a), b) for a, b in (cfg.get("aliases") or {}).items()] + [(fold(b), b) for b in cfg.get("brands") or []]
    names.sort(key=lambda x: -len(x[0]))
    common = {fold(x) for x in cfg.get("commonWordBrands") or []}
    brand = hit = None
    for n, b in names:
        if lead == n or lead.startswith(n + " ") or lead.startswith(n + ","):
            brand, hit = b, n
            break
    if not brand:
        for n, b in names:
            if fold(b) not in common and _word(low, n):
                brand, hit = b, n
                break
    if brand:
        out["brand"] = brand
        mdl = re.sub(r"\([^)]*\)", " ", ski)
        mdl = mdl.split(",")[0]
        mdl = re.sub(r"(?<![\d.])(?:19|20)\d{2}(?:[/-]\d{2,4})?(?![\d.])|'\d{2}(?:/'?\d{2})?", " ", mdl)
        mdl = LEN_RE.sub(" ", mdl).replace("~", " ")
        mdl = _drop_folded(mdl, hit)
        mdl = GENERIC_SKI.sub(" ", mdl)
        mdl = re.sub(r"\s+", " ", mdl).strip(" -:;/.'\"")
        if re.search(r"[A-Za-z0-9]", mdl) and len(mdl) <= 40:
            out["model"] = mdl
    # underfoot: stated in the title or note, else the first 60-130 number in the model name
    for src in (t, str(note or "")):
        w = None
        m = re.search(r"(?<![\d.])\d{2,3}\s*/\s*(\d{2,3})\s*/\s*\d{2,3}(?![\d.])", src)
        if m and 50 <= int(m.group(1)) <= 150:
            w = int(m.group(1))
        if w is None:
            m = re.search(r"(?<![\d.])(\d{2,3})(?:\s*-\s*\d{2,3})?\s*mm\s*(?:waist|underfoot)\b|\b(?:waist|underfoot)\s*(?:width\s*)?(?:of|is|:)?\s*"
                          r"(\d{2,3})(?![\d.])|(?<![\d.])(\d{2,3})\s*(?:mm\s*)?underfoot\b|\((?:[^()]*?,\s*)?(\d{2,3})\s*mm\)", src, re.I)
            if m:
                v = int(next(g for g in m.groups() if g))
                if 50 <= v <= 150:
                    w = v
        if w is not None:
            out["waistMm"], out["waistFrom"] = w, "ad"
            break
    if "waistMm" not in out and out.get("model"):
        sp_ = re.sub(r"(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])", " ", out["model"])
        for tok in re.findall(r"(?<![\d.])\d+(?:\.\d+)?(?![\d.])", sp_):
            if "." not in tok and 60 <= int(tok) <= 130:
                out["waistMm"], out["waistFrom"] = int(tok), "model name"
                break
    # bindings (the brand's own name is left out of the title words: "Lib Tech" is not a tech binding)
    tl = fold(_drop_folded(t, hit)) if hit else fold(t)
    seg = re.split(r"\s\+\s|\(|,", bind)[0].strip() if bind else ""
    seg = re.sub(r"\s+", " ", re.sub(r"(?<![\d.])(?:19|20)\d{2}(?![\d.])", " ", seg)).strip()
    bl = fold(seg)
    if seg and ACCESSORY.match(seg):
        seg, bl = "", ""
    bbrand = next((b for b in sorted(cfg.get("bindingBrands") or [], key=len, reverse=True) if _word(bl, b)), None)
    if not bbrand:
        bbrand = next((b for k, b in sorted((cfg.get("bindingModels") or {}).items(), key=lambda x: -len(x[0])) if _word(bl, k)), None)
    flat = re.search(r"\b(?:flat|no bindings?|without bindings?|bindings? not included)\b", tl)
    if flat and not bbrand:
        out["bindings"] = "none"
    elif seg or re.search(r"\bbindings?\b|\bmounted\b", tl):
        out["bindings"] = "yes"
        if bbrand:
            out["bindingBrand"] = bbrand
        rest = GENERIC_BIND.sub(" ", seg)
        for b in [bbrand] if bbrand else []:
            rest = re.sub(r"(?<![A-Za-z])" + re.escape(b) + r"(?![A-Za-z])", " ", rest, count=1, flags=re.I)
        if re.search(r"[A-Za-z0-9]", re.sub(r"\s+", " ", rest)) and len(seg) <= 40:
            out["bindingModel"] = re.sub(r"\s+bindings?$", "", seg, flags=re.I).strip()
        tw = {fold(x) for x in cfg.get("titleTypeWords") or []}
        typ = None
        for k in ("xc", "telemark", "touring", "demo"):
            ws = (cfg.get("bindingTypeWords") or {}).get(k) or []
            if any(_word(bl, w) for w in ws) or any(fold(w) in tw and _word(tl, w) for w in ws):
                typ = k
                break
        if typ is None and (bbrand or "bindingModel" in out or _word(tl, "alpine") or seg):
            typ = "alpine"
        if typ:
            out["bindingType"] = typ
    # v2.18: the boot the bindings are set for (the boot & binding check reads these)
    if out.get("bindings") != "none":
        if out.get("bindingModel"):
            out["bindingModel"] = pivot_name(out["bindingModel"], f"{t} ; {note or ''}")
        out.update(read_boot_facts(t, note, seg))
    if re.search(r"\b(?:women'?s|womens|ladies|lady|wmns?)\b", tl) or (out.get("model") and re.search(r"(?<![A-Za-z])W(?![A-Za-z'])", out["model"])):
        out["women"] = True
    return out


# v2.18: what an ad says about the boot its bindings are set for. A number counts only next to words like "BSL",
# "sole", "boot" or "brake", or right after "mounted for"; a range ("28.5-30.5 boot") says nothing about one boot.
NUM_BEFORE = (r"(?<![\d.])(?<!\d[-–])(?<!\d [-–] )(?<!\d to )(?<!\d and )(?<!mm[-–])(?<!mm [-–] )(?<!mm to )(?<!mm and )")
NO_RANGE = r"(?![\d.])(?!\s*(?:mm)?\s*(?:[-–]|to|and)\s*\d)"
BSL_RES = (re.compile(NUM_BEFORE + r"(2[4-9]\d|3[0-9]\d)\s*(?:mm)?\s*(?:bsl|(?:boot\s+)?soles?)\b", re.I),
           re.compile(r"\b(?:bsl|sole(?:\s+length)?)[^\d.;,]{0,15}(2[4-9]\d|3[0-9]\d)" + NO_RANGE, re.I),
           re.compile(r"\b(?:(?:mounted|drilled)\s+(?:for|at)|set\s+(?:up\s+)?for)\s+(?:(?:an?|about|around)\s+|~\s*)*(2[4-9]\d|3[0-9]\d)" + NO_RANGE + r"(?!\s*cm)", re.I))
SIZE_RES = (re.compile(NUM_BEFORE + r"(2[2-9]|3[0-2])(\.5|\.0)?\s*(?:mondo\s*)?(?:ski\s+)?boots?\b", re.I),
            re.compile(r"\b(?:boot\s+size|mondo(?:\s+size)?|(?:mounted|set)\s+for(?:\s+an?)?(?:\s+size)?)\s*:?\s*(2[2-9]|3[0-2])(\.5|\.0)?"
                       + NO_RANGE + r"(?!\s*(?:days?|runs?|uses?|weeks?|months?|hours?|cm|mm)\b)", re.I))
BRAKE_RES = (re.compile(r"(?<![\d.])(\d{2,3})\s*mm\s+(?:wide\s+)?brakes?\b|\bwith\s+(\d{2,3})\s+brakes?\b", re.I),
             re.compile(r"\bbrakes?(?:\s+width)?(?:\s+(?:is|are|of))?\s*:?\s*(\d{2,3})\s*mm\b", re.I))
HOLES_RE = re.compile(r"\bdrilled\s+(?:once\s+|twice\s+)?(?:before|previously)\b|\bpreviously\s+(?:drilled|mounted)\b|"
                      r"\b(?:drilled|mounted)\s+(?:twice|two\s+times|2\s*x|three\s+times|3\s*x)\b|\bre-?(?:drilled|mounted)\b|\bplugged\b|"
                      r"\b(?:old|extra|earlier|previous|prior)\s+(?:binding\s+)?(?:holes?|mounts?|mounting)\b|\b(?:two|2|three|3|multiple)\s+(?:sets?\s+of\s+holes|mounts)\b", re.I)
HOLES_NOT = re.compile(r"\b(?:no|not|never|without|zero|need(?:s|ed)?|be)\s+(?:\w+\s+){0,2}$", re.I)
PIVOT2_RE = re.compile(r"\bpivot\s*2(?:\.0)?(?![\d.])|\b2\.0\s+pivot\b", re.I)


def read_boot_facts(title, note, binding=None):
    """mountedBslMm, mountedBootSize, brakeMm and extraHoles from an ad's title and note. "Drilled once" alone is the
    mount the pair has now, so it isn't extra holes; "drilled once before", "plugged" and "remounted" are."""
    out = {}
    text = f"{title or ''} ; {note or ''}"
    m = next((m for m in (rx.search(text) for rx in BSL_RES) if m), None)
    if m:
        out["mountedBslMm"] = int(m.group(1))
    m = next((m for m in (rx.search(text) for rx in SIZE_RES) if m), None)
    if m:
        out["mountedBootSize"] = float(m.group(1) + (m.group(2) or "")) if m.group(2) == ".5" else int(m.group(1))
    found = [g for rx in BRAKE_RES for m in rx.finditer(text) for g in m.groups() if g]
    found += re.findall(r"\bB(\d{2,3})\b", str(binding or ""))  # Look and Rossignol write the brake as "B115"
    brake = next((int(x) for x in found if 70 <= int(x) <= 160), None)
    if brake is not None:
        out["brakeMm"] = brake
    if any(not HOLES_NOT.search(text[max(0, m.start() - 30):m.start()]) for m in HOLES_RE.finditer(text)):
        out["extraHoles"] = True
    return out


def pivot_name(name, text):
    """A Look Pivot's name with its generation: "Look Pivot 15" is "Look Pivot 2.0 15" when the ad says 2.0 elsewhere."""
    if name and re.search(r"\bpivot\b", name, re.I) and not PIVOT2_RE.search(name) and PIVOT2_RE.search(text or ""):
        return re.sub(r"\b(pivot)\b", r"\1 2.0", name, count=1, flags=re.I)
    return name


def _drop_folded(text, name):
    """Remove the first occurrence of a brand name, matching accents loosely (Völkl, Volkl)."""
    f = fold(text)
    m = re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", f)
    if not m:
        return text
    # fold() can change length only for characters it drops; map positions by folding prefix by prefix
    start = next(i for i in range(len(text) + 1) if len(fold(text[:i])) >= m.start())
    end = next(i for i in range(start, len(text) + 1) if len(fold(text[:i])) >= m.end())
    return text[:start] + " " + text[end:]


def fill_specs(l, s):
    """Fill the specs a kind with a title parser defines from the listing's title. A spec a collector sent (not in
    specsAuto) is never overwritten; ones ds.py filled earlier follow the title if it changes. Returns True if changed."""
    cfg = kind_of(s).get("parse")
    if not cfg or kind_key(s) != "skis":
        return False
    before = (json.dumps(l.get("specs"), sort_keys=True), list(l.get("specsAuto") or []))
    sp = dict(l.get("specs") or {})
    auto = set(l.get("specsAuto") or [])
    got = derive_ski_specs(l.get("title"), l.get("note"), cfg)
    # v2.9, table searches: a length written without "cm" is read when it is one of the lengths the matched model
    # is made in ("Line Blade 176"), and the model name drops that length and any model-year tag ("MY27").
    rows = fair_rows(s)
    if rows:
        if "lengthCm" not in got:
            bl = bare_length(l.get("title"), rows)
            if bl is not None:
                got["lengthCm"] = bl
        if got.get("model"):
            mdl = got["model"]
            if got.get("lengthCm"):
                mdl = re.sub(r"(?<![\d.])" + str(got["lengthCm"]) + r"(?![\d.])", " ", mdl)
            mdl = re.sub(r"(?<![A-Za-z0-9])MY\s*'?\d{2,4}(?![\d.])|(?<![\d.])'?\d{2}\s*[/-]\s*'?\d{2}(?![\d.])|\bseason\b", " ", mdl, flags=re.I)
            mdl = re.sub(r"\s+", " ", mdl).strip(" -:;/.'\"")
            if re.search(r"[A-Za-z0-9]", mdl):
                got["model"] = mdl
            else:
                got.pop("model")
    for k in list(auto):
        if k not in got:
            sp.pop(k, None)
            auto.discard(k)
    for k, v in got.items():
        if k == "waistFrom":
            continue
        if k not in sp or k in auto:
            sp[k] = v
            auto.add(k)
    if "waistMm" in auto and "waistFrom" in got:
        sp["waistFrom"] = got["waistFrom"]
        auto.add("waistFrom")
    elif "waistFrom" in auto and "waistMm" not in auto:
        auto.discard("waistFrom")
    if sp:
        l["specs"] = sp
    else:
        l.pop("specs", None)
    if auto:
        l["specsAuto"] = sorted(auto)
    else:
        l.pop("specsAuto", None)
    return (json.dumps(l.get("specs"), sort_keys=True), list(l.get("specsAuto") or [])) != before


# ---------------------------------------------------------------- fair-price table (v2.9, rules v1.11)
# fair-prices.json holds Cameron's fair used prices: one row per model and model-year group, imported from his CSV
# by a build chat (ds prices import) and never changed by a collector or the page. A search points at its rows with
# priceList (the row's `list`: powder, carver, surf_freestyle, tree_mogul since list r3). For such a "table search"
# the rows are its named models:
# ds.py matches every listing to a row and stamps refRow, refPrice, refBasis and refAlt on it, the same way it
# stamps specs, so the page only reads the stamp and there is one copy of the matching.
#   A row fits a listing when (1) one of the row's search_keywords is in the title's ski part (before "+ <binding>")
#   or in the recorded brand and model, word for word and in order, (2) none of the row's exclude_keywords is there
#   and it isn't a rental version, (3) the length, when known, is one of the row's match_lengths_cm and (4) the
#   model year, when known, is inside the row's model_years. Since v2.14 (rules v1.17) a stated length the model
#   isn't made in, within the kind's parse.lengthRoundCm (1) of a length on a row, fits that row with the length
#   held as not confirmed: a Bent 100 "180" may be a rounded 179. Since v2.15.1 (rules v1.18) not when the ad's note
#   names one of the row's exclude_keywords ("Sold as Bent Chetler 100 180"): that is the other build at its own
#   length, and it fits no row. A named model that fits no row gets refRow "none" and
#   is outside the search. With the year unknown and several rows left, the lowest fair price is used (refPrice)
#   and the highest is kept as refAlt: a listing that would be a deal against refAlt is a lead until its year is
#   settled, never a deal. Row fields keep the CSV's own column names.
FAIR_ROWS = []
FAIR_VERSION = None  # v2.13: the loaded list's version (fair-prices.json listVersion, from the CSV's list_version column)
REF_KEYS = ("refRow", "refPrice", "refBasis", "refAlt")
BIND_SPLIT = re.compile(r"\s\+\s|\s+with\s+|\s+w/\s*", re.I)


def _ints(x, lo, hi):
    return [int(n) for n in re.findall(r"(?<![\d.])\d{2,4}(?![\d.])", str(x if x is not None else "")) if lo <= int(n) <= hi]


def _terms(x):
    return [k.strip() for k in str(x if x is not None else "").split(";") if k.strip()]


def parse_fair_row(r):
    yrs = _ints(r.get("model_years"), 1990, 2100)
    return {"id": str(r.get("id") or ""), "list": str(r.get("list") or "").strip().lower(), "raw": r,
            "kw": _terms(r.get("search_keywords")), "ex": _terms(r.get("exclude_keywords")),
            "years": (min(yrs), max(yrs)) if yrs else None,
            "lengths": set(_ints(r.get("match_lengths_cm"), 80, 230)),
            "made": set(_ints(r.get("lengths_made_cm"), 80, 230)) | set(_ints(r.get("match_lengths_cm"), 80, 230)),
            "fair": num(r.get("fair_used_with_bindings_usd")), "brand": fold(r.get("brand")).strip()}


def set_fair(table):
    global FAIR_ROWS, FAIR_VERSION
    rows = (table or {}).get("rows") if isinstance(table, dict) else None
    FAIR_ROWS = [parse_fair_row(r) for r in (rows or []) if isinstance(r, dict)]
    FAIR_VERSION = (str(table.get("listVersion")).strip() or None) if isinstance(table, dict) and table.get("listVersion") else None


def fair_rows(s):
    pl = str((s or {}).get("priceList") or "").strip().lower()
    return [r for r in FAIR_ROWS if r["list"] == pl] if pl else []


def _toks(x):
    """Words, each split into its letter and digit runs: "S9i 92Ti" -> [["s", "9", "i"], ["92", "ti"]]. A plural
    "s" on a word of five letters or more is dropped, so "Bent Chetlers" and "Blades" read as the model's name."""
    def one(p):
        return p[:-1] if (len(p) >= 5 and p.endswith("s") and not p.endswith("ss")) else p
    return [[one(p) for p in re.findall(r"[a-z]+|\d+", w)] for w in re.findall(r"[a-z0-9]+", fold(x))]


def _flat(toks):
    return [(p, i) for i, w in enumerate(toks) for p in w]


def phrase_at(phrase, flat):
    """Where a phrase sits in a text, word for word and in order: a list of (start, end) positions in `flat`.
    Words written apart in the phrase may be joined in the text ("92 ti" finds "92Ti"); a word written joined in
    the phrase must be joined in the text ("s9i" finds "S9i" but not "S9 I 12 GW", the binding's name)."""
    want = _flat(_toks(phrase))
    n, out = len(want), []
    if not n:
        return out
    for i in range(len(flat) - n + 1):
        if any(flat[i + j][0] != want[j][0] for j in range(n)):
            continue
        ok = True
        for j in range(1, n):
            if want[j][1] == want[j - 1][1] and flat[i + j][1] != flat[i + j - 1][1]:
                ok = False
                break
        if ok:
            out.append((i, i + n))
    return out


def ski_part(title):
    """The title up to the binding: "Line Blade 176 w/ Marker Griffon" -> "Line Blade 176"."""
    return BIND_SPLIT.split(re.sub(r"\s+", " ", str(title or "")).strip(), maxsplit=1)[0]


YEAR_PAIR = re.compile(r"(?<![\d.])(20\d{2})\s*[/-]\s*(20\d{2}|\d{2})(?![\d.])")
YEAR_PAIR2 = re.compile(r"(?<![\d.a-z])'?(\d{2})\s*[/-]\s*'?(\d{2})(?![\d.])")
YEAR_MY = re.compile(r"(?<![a-z0-9])my\s*'?(\d{4}|\d{2})(?![\d.])")
YEAR_ONE = re.compile(r"(?<![\d.])(19[89]\d|20[0-4]\d)(?![\d.])")
YEAR_APOS = re.compile(r"(?<![a-z0-9])'(\d{2})(?![\d/])")


def title_year(text):
    """The model year a title states, or None. A season pair is read as the later season's model year: "25-26",
    "2025/2026" and "2025-26" are 2026; "MY26", "Season 2025", "(2027)" and "'22" are that year."""
    t = fold(text)
    m = YEAR_PAIR.search(t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        b = b if b > 100 else 2000 + b
        return b if b == a + 1 else a
    m = YEAR_MY.search(t)
    if m:
        y = int(m.group(1))
        return y if y > 100 else 2000 + y
    m = YEAR_PAIR2.search(t)
    if m and 10 <= int(m.group(1)) <= 40 and int(m.group(2)) == int(m.group(1)) + 1:
        return 2000 + int(m.group(2))
    m = YEAR_ONE.search(t)
    if m:
        return int(m.group(1))
    m = YEAR_APOS.search(t)
    if m and 0 <= int(m.group(1)) <= 40:
        return 2000 + int(m.group(1))
    return None


def fair_year(l):
    """The listing's model year: the year a collector recorded, else the one its title states (the ski part first,
    then the rest: "… + Salomon Warden 13 bindings 2023" is a 2023 setup)."""
    y = num(l.get("year"))
    if y is not None:
        return int(y)
    return title_year(ski_part(l.get("title"))) or title_year(l.get("title"))


# v2.17: a photo often narrows the model year without naming one ("2024 or 2025": the same graphic two years running).
# yearSpan [first, last] on a listing is what its photos show, from the year guide; year stays what the ad says.
def clean_span(v):
    """A yearSpan as [first, last], or None when it isn't one."""
    if not isinstance(v, (list, tuple)) or len(v) != 2 or any(isinstance(x, bool) or num(x) is None for x in v):
        return None
    lo, hi = int(num(v[0])), int(num(v[1]))
    return [lo, hi] if 1990 <= lo <= hi <= 2100 and hi - lo <= 15 else None


def model_years(l):
    """What is known about a listing's model year, or None: lo and hi (the years it can be), photo (the photos' span or
    None), ad (the year recorded or in the title, or None) and clash (the ad's year is not one the photos show, so both
    stay possible until the seller answers)."""
    span, ad = clean_span(l.get("yearSpan")), fair_year(l)
    if span is None and ad is None:
        return None
    if span is None:
        return {"lo": ad, "hi": ad, "photo": None, "ad": ad, "clash": False}
    if ad is None:
        return {"lo": span[0], "hi": span[1], "photo": span, "ad": None, "clash": False}
    if span[0] <= ad <= span[1]:
        return {"lo": ad, "hi": ad, "photo": span, "ad": ad, "clash": False}
    return {"lo": min(ad, span[0]), "hi": max(ad, span[1]), "photo": span, "ad": ad, "clash": True}


def span_text(lo, hi):
    return str(lo) if lo == hi else f"{lo} or {hi}" if hi == lo + 1 else f"{lo} to {hi}"


def years_text(y):
    """model_years() in words: "2025", "2024 or 2025 from the photos", or what the ad and the photos each say."""
    if not y:
        return "not known"
    if y["clash"]:
        return f"{y['ad']} in the ad but {span_text(*y['photo'])} in the photos"
    return span_text(y["lo"], y["hi"]) + (" from the photos" if y["photo"] and y["ad"] is None else "")


def _kw_hits(rows, flat):
    """Rows with a keyword in the text, each with the positions its keywords cover."""
    out = []
    for r in rows:
        spans = [sp for k in r["kw"] for sp in phrase_at(k, flat)]
        if spans:
            out.append((r, spans))
    return out


def bare_length(title, rows):
    """A length written without "cm" ("Line Blade 176"): the first number in the title, outside the model's own
    name, that is one of the lengths the matched model is made in. None when the title names no table model."""
    for text in (ski_part(title), title):
        flat = _flat(_toks(text))
        hits = _kw_hits(rows, flat)
        if not hits:
            continue
        made = set().union(*[r["made"] for r, _ in hits])
        covered = {i for _, spans in hits for a, b in spans for i in range(a, b)}
        for i, (p, _) in enumerate(flat):
            if i not in covered and p.isdigit() and int(p) in made:
                return int(p)
    return None


def _rental(title_flat, ski_flat, spans, cfg):
    """A rental build of the model, which is a different ski: one of the kind's rentalWords anywhere in the title
    ("rental", "TCX"), or one of its rentalAfterModel words (R, RT) standing right after the model's name."""
    words = {p for p, _ in title_flat}
    for w in cfg.get("rentalWords") or []:
        if fold(w) in words:
            return str(w)
    after = {fold(w) for w in cfg.get("rentalAfterModel") or []}
    for _, b in spans:
        if b >= len(ski_flat) or ski_flat[b][0] not in after:
            continue
        alone = (b + 1 >= len(ski_flat) or ski_flat[b + 1][1] != ski_flat[b][1]) and ski_flat[b - 1][1] != ski_flat[b][1]
        if alone:
            return ski_flat[b][0].upper()
    return None


def fair_match(l, s, rows=None):
    """Which table row prices a listing. None for a search with no table rows. Otherwise a dict: row (the row's id,
    "none" for a named model that fits no row, or None when the ad names no model and stays in unpriced), price,
    alt (the highest fair price still possible while the year is unknown), basis and unknown (what isn't stated).
    yearOpen (v2.17) is true while the model year is still to be settled: nothing gives it, or the years the photos
    leave possible sit on rows with different prices or partly off the table."""
    rows = fair_rows(s) if rows is None else rows
    if not rows:
        return None
    cfg = kind_of(s).get("parse") or {}
    sp = l.get("specs") or {}
    title = str(l.get("title") or "")
    ski_flat = _flat(_toks(ski_part(title)))
    spec_flat = _flat(_toks(f"{sp.get('brand') or ''} {sp.get('model') or ''}"))
    title_flat = _flat(_toks(title))

    def none(why, named=True):
        return {"row": "none", "price": None, "alt": None, "basis": "No fair-price row: " + why, "unknown": [], "named": named}

    hits, in_ski = _kw_hits(rows, ski_flat), True
    if not hits:
        hits, in_ski = _kw_hits(rows, spec_flat), False
    if not hits:
        if sp.get("model"):
            return none("not a model on your list", False)
        if sp.get("brand") and fold(sp["brand"]).strip() not in {r["brand"] for r in rows}:
            return none("not a brand on the table", False)
        return {"row": None, "price": None, "alt": None, "basis": None, "unknown": ["model"], "named": False}
    keep, why = [], ""
    for r, spans in hits:
        bad = next((x for x in r["ex"] if phrase_at(x, ski_flat) or phrase_at(x, spec_flat)), None)
        rent = None if bad else _rental(title_flat, ski_flat, spans if in_ski else [], cfg)
        if bad:
            why = why or f'"{bad}" marks a different model'
        elif rent:
            why = why or f"rental version ({rent})"
        else:
            keep.append(r)
    if not keep:
        return none(why)
    unknown, near_to = [], None
    L = num(sp.get("lengthCm"))
    if L is not None:
        fit = [r for r in keep if int(L) in r["lengths"]]
        if not fit:
            # v2.14: a length the model isn't made in, a centimetre off one on its rows, is most likely that length
            # rounded ("180" for a 179). It fits those rows with the length held until the ad or photos confirm it.
            tol = num(cfg.get("lengthRoundCm")) or 0
            made = set().union(*[r["made"] for r in keep])
            near = [r for r in keep if tol and int(L) not in made and any(abs(int(L) - x) <= tol for x in r["lengths"])]
            if not near:
                want = sorted(set().union(*[r["lengths"] for r in keep]))
                return none(f"{int(L)} cm is not a length on the table ({', '.join(map(str, want))})")
            # v2.15.1: unless the ad's own text names a build the row rules out. Then the odd length is that build's
            # own length, not a rounded one: on Dec 22 three Facebook ads titled "Bent 100 180 cm" said "Bent Chetler
            # 100" in the ad, and 180 is a Bent Chetler 100 length.
            note_flat = _flat(_toks(l.get("note") or ""))
            said = next((x for r in near for x in r["ex"] if phrase_at(x, note_flat)), None)
            if said:
                return none(f'{int(L)} cm is not a length it is made in, and the ad calls it "{said}", a different model')
            keep = near
            near_to = min((x for r in near for x in r["lengths"]), key=lambda x: (abs(int(L) - x), x))
            unknown.append("length")
        else:
            keep = fit
    else:
        unknown.append("length")
    Y = model_years(l)
    if Y is not None:
        fit = [r for r in keep if r["years"] and r["years"][0] <= Y["hi"] and r["years"][1] >= Y["lo"]]
        if not fit:
            return none(f"{years_text(Y)} is not a model year on the table")
        keep = fit
    priced = [r for r in keep if r["fair"]]
    # v2.17: years that all sit on rows with one fair price count as settled ("2024 or 2025" on a 2024-2025 row).
    open_ = Y is None or (Y["lo"] != Y["hi"] and (len({r["fair"] for r in keep}) != 1 or not all(
        any(r["years"][0] <= y <= r["years"][1] for r in keep) for y in range(Y["lo"], Y["hi"] + 1))))
    if not priced:
        return {"row": None, "price": None, "alt": None, "basis": None, "unknown": unknown, "named": True}
    best = min(priced, key=lambda r: (r["fair"], r["id"]))
    top = max(r["fair"] for r in priced)
    raw = best["raw"]
    name = str(raw.get("ski") or raw.get("model") or "")
    ver = f"{raw.get('version') or 'table row'} {raw.get('model_years') or ''}".strip()
    if open_ and (len(priced) > 1 or Y is not None):
        unknown.append("year")
        basis = f"{name}: year {'unknown' if Y is None else years_text(Y)}, priced as {ver}"
    else:
        basis = f"{name}, {ver}"
    if near_to is not None:
        basis += f"; {int(L)} cm is not a length it is made in, likely {near_to} (not confirmed)"
    elif "length" in unknown:
        basis += "; length not stated"
    return {"row": best["id"], "price": best["fair"], "alt": top if top > best["fair"] else None, "basis": basis,
            "unknown": unknown, "named": True, "nearLength": near_to, "yearOpen": open_}


def stamp_of(m):
    """The refRow, refPrice, refBasis and refAlt a fair_match() verdict stamps (only the keys that are set)."""
    out = {}
    if not m:
        return out
    whole = lambda v: int(v) if float(v).is_integer() else v  # $325, not 325.0, in the stored file
    if m["row"] == "none":
        out.update(refRow="none", refBasis=m["basis"])
    elif m["row"]:
        out.update(refRow=m["row"], refPrice=whole(m["price"]), refBasis=m["basis"])
        if m.get("alt"):
            out["refAlt"] = whole(m["alt"])
    return out


def stamp_stale(l, m):
    """True when a listing's stored stamp (refRow, refPrice, refAlt) is not what the loaded table says now (v2.13):
    the table changed and the listing wasn't re-priced. `ds prices stamp` fixes it."""
    want = stamp_of(m)
    return (l.get("refRow"), num(l.get("refPrice")), num(l.get("refAlt"))) != (want.get("refRow"), num(want.get("refPrice")), num(want.get("refAlt")))


def stamp_fair(l, s):
    """Write the table's verdict on a listing of a table search (refRow, refPrice, refBasis, refAlt). ds.py owns
    these fields for a table search; a search with no table rows keeps what its collector wrote. Since v2.13 the
    model year a title states is also kept as the listing's year when no year was recorded, so the page and every
    check read one year. True if changed."""
    m = fair_match(l, s)
    if m is None:
        return False
    before = tuple(l.get(k) for k in REF_KEYS + ("year",))
    if num(l.get("year")) is None:
        y = title_year(ski_part(l.get("title"))) or title_year(l.get("title"))
        if y:
            l["year"] = y
    for k in REF_KEYS:
        l.pop(k, None)
    l.update(stamp_of(m))
    return tuple(l.get(k) for k in REF_KEYS + ("year",)) != before


def fair_queries(rows):
    """The table's search keywords with repeats and covered phrases dropped: "line sakana" is left out when
    "sakana" is there, because a search for the shorter phrase already finds it."""
    seen, kws = set(), []
    for r in rows:
        for k in r["kw"]:
            key = tuple(p for p, _ in _flat(_toks(k)))
            if key and key not in seen:
                seen.add(key)
                kws.append((k.lower(), key))
    def inside(a, b):
        return len(a) < len(b) and any(b[i:i + len(a)] == a for i in range(len(b) - len(a) + 1))
    return [k for k, key in kws if not any(inside(o, key) for _, o in kws)]


# ---------------------------------------------------------------- boot & binding check (v2.18, rules v1.21)
# rules.json "bootCheck" holds Cameron's boot (sole length and sole type), a table of how far each binding's heel
# moves and whether its toe takes GripWalk, what a remount costs, and the limits below. For every ski listing with
# bindings, boot_fit() compares the ad's facts (specs mountedBslMm or mountedBootSize, bindingModel, brakeMm,
# extraHoles) with that boot and gives one of four results, saved on the listing as bootFit:
#   fits     the sole is within half the heel's total adjustment (or inside a demo binding's range), the toe takes
#            GripWalk, and the brake, when stated, is at least as wide as the ski
#   heel     the gap is more than that but at most maxGapMm: the heel piece likely has to be moved (remountCost added)
#   remount  the gap is over maxGapMm, the toe doesn't take GripWalk, or the brake is narrower than the ski
#   unknown  the ad doesn't say enough, or the binding isn't in the table: no cost added, ask the seller
# The page and the emails only show bootFit, so they can't disagree. score() adds bootFit.add to the cost and works
# the check out again from the rules as loaded now; a saved result that differs in status or cost blocks a deal until
# `ds boot` re-checks the listings, the same guard as a stale fair-price stamp. Nothing here is a safety sign-off.
BOOT = {}
BOOT_KEYS = ("status", "add")  # what makes a saved result stale; wording alone never blocks a deal


def set_boot(rules):
    global BOOT
    b = (rules or {}).get("bootCheck")
    BOOT = b if isinstance(b, dict) and num((b.get("boot") or {}).get("bslMm")) else {}


def boot_applies(l, s):
    """The check covers every ski listing but a flat pair, which has no bindings to check."""
    return bool(BOOT) and kind_key(s) == "skis" and (l.get("specs") or {}).get("bindings") != "none"


def _has_words(phrase, words):
    want = words_of(phrase)
    return bool(want) and all(w in words for w in want)


def binding_row(l):
    """(name, table row or None, takes GripWalk: True, False or None when the ad doesn't say). Rows are tried in the
    table's order: a row fits when every word of one of its `match` phrases is in the binding's name and no `not` word is."""
    sp = l.get("specs") or {}
    title = re.sub(r"\s+", " ", str(l.get("title") or "")).strip()
    name = pivot_name(re.sub(r"\s+", " ", str(sp.get("bindingModel") or "")).strip(), f"{title} ; {l.get('note') or ''}")
    if not name:
        return "", None, None
    words = set(words_of(name))
    # A demo binding: "demo" in its name, or its type when a collector recorded it or the title says so after the ski's
    # own name ("DEMO Line Blade + Griffon 13" is a demo ski, not a demo binding).
    after = fold(title[len(ski_part(title)):])
    demo = "demo" in words or (sp.get("bindingType") == "demo" and ("bindingType" not in (l.get("specsAuto") or [])
                                                                      or bool(re.search(r"\b(?:demo|adjustable|rental)\b", after))))
    says = any(_has_words(w, words) for w in BOOT.get("gripWalkWords") or [])
    ys = model_years(l)  # a Pivot with no generation named is the 2.0 only when every year it can be is late enough
    year = ys["lo"] if ys else None
    for r in BOOT.get("bindings") or []:
        if any(_has_words(x, words) for x in r.get("not") or []):
            continue
        if r.get("demo"):
            if not demo:
                continue
        elif not any(_has_words(x, words) for x in r.get("match") or []):
            if not (r.get("fromYear") and year is not None and year >= r["fromYear"] and any(_has_words(x, words) for x in r.get("matchFromYear") or [])):
                continue
        g = r.get("gripWalk")
        takes = True if g == "yes" else False if g == "no" else None if g == "check" else (
            True if says or any(_has_words(x, words) for x in r.get("gripWalkNames") or []) else None)
        return name, r, takes
    return name, None, True if says else None


def _mm(v):
    return f"{v:g}"


def boot_fit(l, s):
    """The boot & binding check on one listing, or None when it doesn't apply. See the notes above for the results."""
    if not boot_applies(l, s):
        return None
    sp = l.get("specs") or {}
    mine = num(BOOT["boot"]["bslMm"])
    sole = BOOT["boot"].get("sole") or "GripWalk"
    limit = num(BOOT.get("maxGapMm")) or 30
    cost = num(BOOT.get("remountCost")) or 0
    money_more = f"more than {money(cost)}"
    name, row, takes = binding_row(l)
    # the sole length it is mounted for: stated, else estimated from the boot size (halves share a shell)
    bsl, est, size = num(sp.get("mountedBslMm")), False, num(sp.get("mountedBootSize"))
    if bsl is not None and not 230 <= bsl <= 400:
        bsl = None  # not a sole length (a boot size or a ski length in the wrong field)
    if bsl is None and size is not None:
        bsl = num((BOOT.get("bootSizes") or {}).get(str(int(size))))
        est = bsl is not None
    gap = None if bsl is None else bsl - mine
    way = "" if gap is None else ("the same as your boot" if gap == 0 else f"{_mm(abs(gap))} {'over' if gap > 0 else 'under'} your {_mm(mine)}")
    mounted = "" if gap is None else (f"Mounted for a {_mm(size)} boot, about {_mm(bsl)} mm, {way}" if est else f"Mounted for {_mm(bsl)} mm, {way}")
    demo = bool(row and row.get("demo"))
    lo, hi = (row.get("fitsMm") or [None, None]) if demo else (None, None)
    in_range = demo and lo is not None and lo <= mine <= hi
    half = num(row.get("moveMm")) / 2 if row and num(row.get("moveMm")) else None
    # the ski's waist: the fair-price row's own, else the width on the listing
    fr = next((r["raw"] for r in FAIR_ROWS if r["id"] == l.get("refRow")), {})
    waist = num(fr.get("waist_mm")) or num(sp.get("waistMm"))
    brake = num(sp.get("brakeMm"))
    out, notes = [], []
    if takes is False:
        out.append(f"{name} doesn't take {sole} soles: it needs new bindings, which cost {money_more}")
    if brake is not None and waist is not None and brake < waist:
        out.append(f"The {_mm(brake)} mm brake is narrower than the ski ({_mm(waist)} mm): it needs a brake swap, which costs {money_more}")
    if gap is not None and abs(gap) > limit and not demo:
        out.append(f"{mounted}: too far to move the heel, so the bindings have to be mounted again")
    if demo and not in_range and lo is not None:
        out.append(f"This demo binding adjusts {_mm(lo)} to {_mm(hi)} mm, which leaves out your {_mm(mine)}")
    if out:
        status, why = "remount", ". ".join(out)
        est = est and gap is not None and abs(gap) > limit and not demo
    elif not name:
        status, why = "unknown", "The ad doesn't name the binding" + (f". {mounted}" if mounted else "")
    elif demo and takes:
        status, why, est = "fits", f"Demo binding, adjusts {_mm(lo)} to {_mm(hi)} mm, takes {sole}", False
    elif demo:
        status, why = "unknown", f"Demo binding, adjusts {_mm(lo)} to {_mm(hi)} mm, so the length fits, but the ad doesn't say it takes {sole}"
    elif half is None:
        status, why = "unknown", f"{name} isn't in the binding table" + (f". {mounted}" if mounted else ", and the ad gives no sole length or boot size")
    elif gap is None:
        status, why = "unknown", f"The ad gives no sole length or boot size for the {name}"
    elif abs(gap) > half:
        status, why = "heel", f"{mounted}. The heel moves about {_mm(half)} mm each way"
        if takes is None:
            notes.append(row.get("gripWalkNote") or f"{sole} not stated: ask the seller")
    elif takes:
        status, why = "fits", f"{mounted}. The heel moves about {_mm(half)} mm each way, and it takes {sole}"
    else:
        status, why = "unknown", f"{mounted}, so the length fits, but " + (row.get("gripWalkNote") or f"the ad doesn't say it takes {sole}")
    if status == "unknown":
        est = False
    if sp.get("extraHoles") is True:
        notes.append("Drilled before: ask for a photo of the plugs")
    if brake is None and waist is not None and status != "unknown":
        notes.append(f"Brake width not stated (needs {math.ceil(waist / 10) * 10} mm)")
    wide = num(BOOT.get("brakeWideMm"))
    if brake is not None and waist is not None and wide is not None and brake - waist > wide:
        notes.append(f"The {_mm(brake)} mm brake is {_mm(brake - waist)} mm wider than the ski")
    fit = {"status": status, "why": why[:1].upper() + why[1:]}
    if est:
        fit["est"] = True
    if notes:
        fit["notes"] = notes
    if status in ("heel", "remount") and cost:
        fit["add"] = int(cost) if float(cost).is_integer() else cost
    return fit


def boot_stale(l, fit):
    """True when the saved result isn't what the rules say now in status or cost. Rules with no bootCheck turn the
    check off, so nothing waits for it."""
    if not BOOT:
        return False
    have, want = l.get("bootFit") or {}, fit or {}
    return tuple(have.get(k) for k in BOOT_KEYS) != tuple(want.get(k) for k in BOOT_KEYS)


def stamp_boot(l, s):
    """Save the check's result on the listing (bootFit). ds.py owns the field. True if changed."""
    fit, had = boot_fit(l, s), l.get("bootFit")
    if fit is None:
        l.pop("bootFit", None)
    else:
        l["bootFit"] = fit
    return l.get("bootFit") != had


def boot_label(fit):
    if not fit:
        return ""
    return str((BOOT.get("labels") or {}).get(fit.get("status")) or fit.get("status")) + (" (est.)" if fit.get("est") else "")


def boot_line(fit):
    """The check as one line for the emails: result, cost added, why, notes, the question for the seller, the shop line."""
    if not fit:
        return None
    ask = str(BOOT.get("askSeller") or "").replace("{bsl}", _mm(num(BOOT["boot"]["bslMm"]))).replace("{sole}", str(BOOT["boot"].get("sole") or "")) if BOOT else ""
    bits = [f"Boot & binding check: {boot_label(fit)}" + (f", {money(fit['add'])} added to the cost" if fit.get("add") else ""), fit.get("why")]
    bits += fit.get("notes") or []
    if fit.get("status") == "unknown" and ask:
        bits.append(f'Ask the seller: "{ask}"')
    bits.append(BOOT.get("shopNote"))
    return " · ".join(str(b) for b in bits if b)


# ---------------------------------------------------------------- search limits (v2.5, mirrors itemOutside() in index.html)
def item_outside(l, s):
    """Which of the search's item limits a listing is outside: "year" (minYear/maxYear), "miles" (maxMiles) and,
    since v2.6, a spec key such as "lengthCm" (search.specLimits) or "model" (search.models). An unknown never counts. score() adds "price" (over maxPrice) and "ship" (shipOutside, past
    radiusMi and ships is false). Year and miles also keep a listing out of the market median; the ceiling and
    the ship rule don't, since they are about Cameron, not the market. Exclude words stay with the collector."""
    lo, hi = num(s.get("minYear")), num(s.get("maxYear"))
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    m, mx = num(l.get("miles")), num(s.get("maxMiles"))
    ys = model_years(l) if clean_span(l.get("yearSpan")) else None  # v2.17: outside only when none of the years fits
    y1 = y2 = num(l.get("year"))
    if ys:
        y1, y2 = ys["lo"], ys["hi"]
    out = []
    if y1 is not None and ((lo is not None and y2 < lo) or (hi is not None and y1 > hi)):
        out.append("year")
    if m is not None and mx is not None and m > mx:
        out.append("miles")
    # v2.6: the kind's spec limits (ski length, underfoot, bindings, binding type) and named models
    out.extend(spec_outside(l, s))
    return out


def outside_hidden(l, sc):
    """Outside the search's limits and not marked watching or contacted: out of the open list (page: Status: Outside search)."""
    return bool(sc.get("outside")) and (l.get("status") or "new") == "new"


def market_for(s, sid, listings, nums):
    if s.get("pricing") == "per-item":
        return {"value": None, "perItem": True, "basis": "each listing against its own model's fair used price"}
    mp = num(s.get("marketPrice"))
    if mp:
        return {"value": mp, "basis": "set by Cameron"}
    prices = sorted(float(l["price"]) for l in listings.values()
                    if l.get("searchId") == sid and l.get("status") != "passed" and not l.get("gone")
                    and not branded(l, nums.get("brandedWords", [])) and (l.get("check") or {}).get("status") != "failed"
                    and num(l.get("price")) and not item_outside(l, s))
    if not prices:
        return {"value": None, "basis": "no listings yet"}
    n = len(prices)
    med = prices[n // 2] if n % 2 else (prices[n // 2 - 1] + prices[n // 2]) / 2
    return {"value": med, "basis": f"median of {n} listing{'s' if n != 1 else ''}"}


def table_holds(l, s, m, home, r):
    """What a deal-priced listing of a table search still needs before it can be a deal (v2.13, rules v1.16).
    An alert names one row, so the model year and length must be known; the pair must have bindings mounted; and
    past the radius it must ship (shipOutside). An unknown never puts a listing outside the search; it holds it as
    a lead until the photo check or the seller settles it. Since v2.14 a stated length that isn't one of the row's
    match lengths (one a centimetre off, see fair_match) is held too; the page reads the same off the row."""
    if not m or m.get("row") in (None, "none"):
        return []
    sp = l.get("specs") or {}
    out = []
    if m.get("yearOpen", fair_year(l) is None):
        out.append("year")
    L = num(sp.get("lengthCm"))
    row = next((x for x in FAIR_ROWS if x["id"] == m["row"]), None)
    if L is None or (row is not None and int(L) not in row["lengths"]):
        out.append("length")
    if sp.get("bindings") != "yes":
        out.append("bindings")
    if s.get("shipOutside") and r is not None and s.get("zip") and not (home is not None and home <= r) and l.get("ships") is not True:
        out.append("shipping")
    return out


HOLD_TEXT = {"year": "the model year", "length": "the length", "bindings": "bindings mounted", "shipping": "that it ships",
             "condition": "its condition"}


# ---------------------------------------------------------------- condition from the photos (v2.17, mirrors condOf() in index.html)
def cond_cfg(s):
    """The kind's condition scale (rules.json kinds.<kind>.condition: parts, grades, serious), or None when it has none."""
    c = kind_of(s).get("condition")
    return c if isinstance(c, dict) and c.get("grades") else None


def _keyed(items):
    return {str(x.get("key")): x for x in items or [] if isinstance(x, dict) and x.get("key")}


def cond_of(l, s):
    """What the photo check says about a listing's condition: None when its kind has no scale; else grade (None when no
    check has rated it), say (the grade in words), blocks (the grade keeps it from being a deal), and the parts seen, not shown and damaged."""
    cfg = cond_cfg(s)
    if not cfg:
        return None
    c = (l.get("check") or {}).get("condition")
    g = _keyed(cfg.get("grades")).get(str(c.get("grade"))) if isinstance(c, dict) else None
    if not g:
        return {"grade": None, "say": "", "blocks": False, "seen": {}, "notShown": [], "damage": []}
    return {"grade": g["key"], "say": g.get("say") or g.get("label") or g["key"], "blocks": bool(g.get("blocks")), "seen": c.get("seen") or {},
            "notShown": c.get("notShown") or [], "damage": c.get("damage") or []}


def damage_text(keys, cfg):
    ser = _keyed(cfg.get("serious"))
    return ", ".join((ser.get(k) or {}).get("label") or k for k in keys)


def condition_line(l, s):
    """The PHOTOS line for a deal email and ds score: "Good condition, 2024 or 2025 from the photos · topsheets: light
    scuffs near the tips · bases: clean · not shown: edges, sidewalls". None when the kind has no condition scale."""
    cfg, c = cond_cfg(s), cond_of(l, s)
    if not cfg:
        return None
    y = model_years(l)
    yt = years_text(y) if y else "model year not known"
    if not c["grade"]:
        return f"condition not rated yet, {yt}"
    parts = _keyed(cfg.get("parts"))
    name = lambda k: str((parts.get(k) or {}).get("label") or k).lower()
    bits = [c["say"] + (f" ({damage_text(c['damage'], cfg)})" if c["damage"] else "") + f", {yt}"]
    bits += [f"{name(k)}: {c['seen'][k]}" for k in parts if c["seen"].get(k)]
    if c["notShown"]:
        bits.append("not shown: " + ", ".join(name(k) for k in c["notShown"]))
    return " · ".join(bits)


def clean_condition(c, cfg):
    """(condition, None) as it is stored, or (None, what is wrong with it). notShown is worked out here: every part
    the check says nothing about, so a part the photos don't show can never go unmentioned."""
    if not isinstance(c, dict):
        return None, "condition must be an object {grade, seen, damage}"
    parts, grades, serious = _keyed(cfg.get("parts")), _keyed(cfg.get("grades")), _keyed(cfg.get("serious"))
    g = grades.get(str(c.get("grade") or ""))
    if not g:
        return None, f"condition.grade must be one of {', '.join(grades)}"
    seen = c.get("seen") or {}
    if not isinstance(seen, dict) or [k for k in seen if k not in parts]:
        return None, f"condition.seen takes one short sentence for each part the photos show, out of {', '.join(parts)}"
    seen = {k: re.sub(r"\s+", " ", str(v)).strip()[:140] for k, v in seen.items() if v and str(v).strip()}
    dmg = c.get("damage") or []
    dmg = [dmg] if isinstance(dmg, str) else dmg
    if not isinstance(dmg, list) or [k for k in dmg if k not in serious]:
        return None, f"condition.damage takes only serious damage, out of {', '.join(serious)}; anything lighter goes in seen"
    if dmg and not g.get("damage"):
        return None, f"{damage_text(dmg, cfg)} is serious damage: the grade is {next((k for k, x in grades.items() if x.get('damage')), 'damaged')}"
    if g.get("damage") and not dmg:
        return None, f"grade {g['key']} needs damage: which of {', '.join(serious)}. Scuffs and wear alone are not {g['key']}"
    if not seen and not g.get("blocks"):
        return None, f"condition.seen must say what the photos show for at least one of {', '.join(parts)}"
    out = {"grade": g["key"], "seen": seen, "notShown": [k for k in parts if k not in seen]}
    if dmg:
        out["damage"] = list(dict.fromkeys(dmg))
    if c.get("at"):
        out["at"] = str(c["at"])
    return out, None


def needs_condition(l, s):
    """True when a photo check passed this listing without rating its condition (one from before v2.17, or from a run
    that didn't). A check Cameron confirmed himself stands as it is."""
    chk = l.get("check") or {}
    c = cond_of(l, s)
    return bool(c and not c["grade"] and chk.get("status") == "passed" and int(num(chk.get("level")) or 0) >= 2
                and CONFIRMED.lower() not in str(chk.get("summary") or "").lower())


def score(l, s, market, nums):
    kd = kind_of(s)
    # v2.13: a table search is scored against the table as it is loaded now, not the stamp saved on the listing,
    # so a row that left the list can never make a deal. A stamp that disagrees (stale) blocks a deal until
    # `ds prices stamp` re-prices the listing, so the page and the email never disagree.
    table = bool(s.get("priceList")) and s.get("pricing") == "per-item"
    fm = fair_match(l, s) if table else None
    stale = bool(table and fm is not None and stamp_stale(l, fm))
    live_ref = stamp_of(fm) if table else {}
    if table:
        ref = num(live_ref.get("refPrice"))
    else:
        ref = num(l.get("refPrice")) if s.get("pricing") == "per-item" else market["value"]
    price = num(l.get("price"))
    r = num(s.get("radiusMi"))
    home = miles_between(zip_coords(s.get("zip")), coords_for(l))
    if home is None and isinstance(l.get("distanceMi"), (int, float)):
        home = l["distanceMi"]
    in_radius = True if (r is None or not s.get("zip")) else (home is not None and home <= r)
    # v2.6 shipping estimate: a ship-in listing (past radiusMi, or no location and it ships) with no shipping price
    # is judged on price + the kind's shipEstimate until the ad shows the real cost.
    est = num(kd.get("shipEstimate"))
    ship_in = r is not None and bool(s.get("zip")) and (home > r if home is not None else l.get("ships") is True)
    ship_cost = num(l.get("shipCost"))
    ship_est = est if (est and ship_in and l.get("ships") is not False and ship_cost is None) else None
    paid = None if price is None else price + (ship_cost if ship_cost is not None else (ship_est or 0))
    # v2.18: a likely remount (boot & binding check) is part of what the pair costs. It never touches the fair price,
    # the search's price ceiling or how hard the ad is checked: `paid` is the price with shipping, `cost` adds the remount.
    fit = boot_fit(l, s)
    stale_boot = boot_stale(l, fit)
    stale = stale or stale_boot
    boot_add = (num((fit or {}).get("add")) or 0) if paid is not None else 0
    cost = None if paid is None else paid + boot_add
    pct = (ref - cost) / ref if (ref and cost is not None) else None
    pct_paid = (ref - paid) / ref if (ref and paid is not None) else None
    thr = (num(s.get("dealPct")) if num(s.get("dealPct")) is not None else nums.get("dealPctDefault", 15)) / 100
    ceiling = num(s.get("maxPrice"))
    under_market = pct is not None and pct >= thr
    under_ceiling = True if ceiling is None else (paid is not None and paid <= ceiling)
    reachable = not (s.get("shipOutside") and r is not None and home is not None and home > r and l.get("ships") is False)
    brand = branded(l, nums.get("brandedWords", [])) and s.get("allowBranded") is not True
    verified = l.get("verified") is not False
    chk = l.get("check") or {}
    exceptional = pct_paid is not None and (pct_paid >= nums.get("exceptionalPct", 35) / 100 or
                                       (pct_paid >= nums.get("exceptionalPrivatePct", 25) / 100 and l.get("sellerType") == "private"))
    need = 3 if exceptional else 2
    passed = chk.get("status") == "passed" and int(chk.get("level") or 0) >= need
    failed = chk.get("status") == "failed"
    confirmed = max([x for x in (l.get("lastChecked"), l.get("lastSeen"), chk.get("at")) if x] or [""])
    # v2.7: a search that runs every few days keeps its prices fresh until its next run (the window grows by the
    # days between runs), so a checked deal doesn't drop to "being checked" on the days it isn't searched.
    fresh = hours_since(confirmed) <= nums.get("priceFreshHours", 24) + cycle_hours(s)
    live = not l.get("gone")
    outside = item_outside(l, s)
    if table and live_ref.get("refRow") == "none" and "row" not in outside:
        outside.append("row")
    if ceiling is not None and paid is not None and paid > ceiling:
        outside.append("price")
    if not reachable:
        outside.append("ship")
    fits = not outside
    holds = table_holds(l, s, fm, home, r) if table else []
    # v2.17: for a kind with a condition scale (skis), a pair a photo check passed without rating its condition is held
    # until it is rated, and one rated damaged is never a deal, whatever its check says.
    if needs_condition(l, s):
        holds.append("condition")
    cond = cond_of(l, s)
    cond_blocks = bool(cond and cond["blocks"]) and CONFIRMED.lower() not in str(chk.get("summary") or "").lower()
    is_deal = (live and fits and under_market and under_ceiling and reachable and verified and not brand and passed and fresh
               and not holds and not stale and not cond_blocks)
    # v2.9, table searches: while the model year is unknown the listing is priced as the cheapest version it could
    # be (refPrice) and refAlt holds the dearest. One that would be a deal against refAlt is a lead, so the photo
    # check can settle the year. Since v2.13 no listing with an unknown year is a deal (holds above).
    alt = num(live_ref.get("refAlt")) if table else None
    alt_pct = (alt - cost) / alt if (alt and cost is not None) else None
    year_lead = alt_pct is not None and alt_pct >= thr and not under_market
    lead = live and fits and (under_market or year_lead) and under_ceiling and reachable and not brand and not is_deal and not failed
    # v2.9: a live comp a collector recorded (compPrice) more than numbers.compGapPct from the table's price.
    comp, gap = (num(l.get("compPrice")) if table else None), num(nums.get("compGapPct", 20))
    comp_gap = (comp - ref) / ref if (comp and ref) else None
    comp_flag = comp_gap is not None and gap is not None and abs(comp_gap) > gap / 100
    # What a lead is waiting on (v2.1). A caution verdict is settled until the price changes after it or it
    # passes numbers.recheckCheckDays; until then it is not photo work, it is "has concerns" for Cameron.
    chk_at = chk.get("at") or ""
    settled = (chk.get("status") == "caution" and hours_since(chk_at) <= nums.get("recheckCheckDays", 7) * 24
               and str(l.get("priceChangedAt") or "") <= chk_at)
    concern = lead and settled
    reconfirm = lead and passed and not fresh and not holds
    photo_work = lead and (not passed or bool(holds)) and not settled
    # v2.13: ready to email = a deal whose ad was opened with a live sign (v2.12.1) in the last
    # numbers.alertOpenHours hours, so the email rests on the ad itself, not a results card or an old read.
    open_h = num(nums.get("alertOpenHours"))
    opened = bool(l.get("liveSign")) and hours_since(l.get("liveAt")) <= (open_h if open_h is not None else 2)
    ready = is_deal and opened
    return {"pct": pct, "ref": ref, "cost": cost, "isDeal": is_deal, "lead": lead, "checkFailed": failed,
            "holds": holds, "stale": stale, "staleBoot": stale_boot, "ready": ready, "openedRecently": opened,
            "concern": concern, "reconfirm": reconfirm, "photoWork": photo_work,
            "needLevel": need, "branded": brand, "underMarket": under_market, "underCeiling": under_ceiling,
            "inRadius": in_radius, "homeDist": None if home is None else round(home), "fresh": fresh,
            "checkPassed": passed, "outside": outside, "shipEst": ship_est, "nearFirst": bool(kd.get("nearFirst")),
            "damaged": bool(cond and cond["damage"]) and cond_blocks, "yearLead": lead and year_lead, "alt": alt, "bootFit": fit, "bootAdd": boot_add, "compGap": comp_gap if comp_flag else None}


# ---------------------------------------------------------------- probably gone (v2.4, mirrors probablyGone() in index.html)
def site_read_at(sites, source, sid):
    """Latest time a route covering this search read the site fine (state ok or partial)."""
    best = ""
    for k in ("pc", "cloud"):
        r = (sites.get(source) or {}).get(k)
        if not isinstance(r, dict) or (isinstance(r.get("searches"), list) and sid not in r["searches"]):
            continue
        for t in (r.get("lastOk"), r.get("at") if r.get("state") in ("ok", "partial") else None):
            if t and str(t) > best:
                best = str(t)
    return best or None


def last_evidence(l):
    """The last time anything showed the listing was live: a search result, an opened ad or a check."""
    return max([str(x) for x in (l.get("lastSeen"), l.get("lastChecked"), (l.get("check") or {}).get("at"), l.get("foundAt")) if x] or [""]) or None


def probably_gone(l, sc, sites, nums):
    """Days unseen when an open listing counts as probably gone, else None. Probably gone = status new, not
    priced like a deal, nothing has shown it for numbers.probablyGoneDays days, and its site has been read
    fine since that many days after it was last seen (so a paused or blocked site hides nothing). Nothing is
    stored: the next search result or opened ad that shows it brings it back."""
    days = float(nums.get("probablyGoneDays", 7) or 0)
    if days <= 0 or l.get("gone") or (l.get("status") or "new") != "new":
        return None
    ev = parse_iso(last_evidence(l))
    if not ev:
        return None
    age = (datetime.now(timezone.utc) - ev).total_seconds() / 86400
    if age < days or (sc["underMarket"] and sc["underCeiling"]):
        return None
    read = parse_iso(site_read_at(sites, l.get("source"), l.get("searchId")))
    if not read or read < ev + timedelta(days=days):
        return None
    return int(age)


# ---------------------------------------------------------------- schedule (v2.7, rules v1.9; mirrors the schedule code in index.html)
# Each search has an on/off switch (active) and a frequency (everyDays: 1 = every day, 3 = every 3 days, 7 = weekly),
# both Cameron's. Time is counted in search days: a search day runs from rules.json schedule.dayStartHour (17, 5 pm)
# to the same hour the next day, in schedule.timezone (America/Denver), so the evening runs (cloud 6:06 pm, PC 8:36 pm)
# open a new day and the cloud's overnight and daytime runs belong to the evening before. A search is due for a
# collector when it is on and that collector has no counted run of it yet, or Cameron turned it on (activeSince)
# after that collector's last run of it, or everyDays search days have passed since that run. A run record counts
# unless it is marked skipped (PC offline, rules unreadable). Each collector keeps its own count, so a PC that was
# off catches up on its next run. Due searches are worked out once per run and kept in .ds-due, so run records
# written later in the same run don't change the answer.
# Run now (v2.10, rules v1.12): the page's Run now button stamps runRequest (a time) on a search. A search that is on
# is also due for a collector while that request is open for it: the collector has no counted run of the search
# since the request, the request is under schedule.runNow.openHours (24) old, and the collector's last counted run
# of the search is at least schedule.runNow.gapHours (3) old, so a forced pull can't repeat within 3 hours. Nothing
# clears the request: the run that answers it is simply newer than it. Collectors never write runRequest.
PLAN = ".ds-due"
PLAN_HOURS = 4
SKIP_NOTE = re.compile(r"PC offline|run skipped|rules record unreadable", re.I)


def schedule_cfg(rules):
    sc = (rules or {}).get("schedule") or {}
    ds = num(sc.get("dayStartHour"))
    runs = sc.get("runs") if isinstance(sc.get("runs"), dict) else {}
    rn = sc.get("runNow") if isinstance(sc.get("runNow"), dict) else {}
    gap, opn = num(rn.get("gapHours")), num(rn.get("openHours"))
    return {"tz": str(sc.get("timezone") or "America/Denver"), "dayStart": int(ds) if ds is not None else 17,
            "runs": {k: [str(t) for t in (v if isinstance(v, list) else [v])] for k, v in runs.items()},
            "reqGapH": gap if gap is not None else 3, "reqOpenH": opn if opn is not None else 24}


def _us_mountain_offset(dt):
    """UTC offset in hours for America/Denver when zoneinfo has no tz database: MDT (-6) from the second Sunday
    of March 2 am to the first Sunday of November 2 am, MST (-7) otherwise."""
    y = dt.year
    mar = datetime(y, 3, 8, tzinfo=timezone.utc)
    start = mar + timedelta(days=(6 - mar.weekday()) % 7, hours=9)       # 2 am MST = 09:00 UTC
    nov = datetime(y, 11, 1, tzinfo=timezone.utc)
    end = nov + timedelta(days=(6 - nov.weekday()) % 7, hours=8)         # 2 am MDT = 08:00 UTC
    return -6 if start <= dt < end else -7


def to_local(dt, tzname):
    try:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo(tzname)).replace(tzinfo=None)
    except Exception:
        off = _us_mountain_offset(dt) if tzname in ("America/Denver", "US/Mountain", "MST7MDT") else 0
        return (dt + timedelta(hours=off)).replace(tzinfo=None)


def search_day(when, cfg):
    """The search day (a date) an ISO time or aware datetime falls in."""
    dt = when if isinstance(when, datetime) else parse_iso(when)
    if not dt:
        return None
    return (to_local(dt, cfg["tz"]) - timedelta(hours=cfg["dayStart"])).date()


def every_days(s):
    n = num((s or {}).get("everyDays"))
    return max(1, min(30, int(n))) if n else 1


def cycle_hours(s):
    """Extra hours a search that runs every few days gets on its freshness and connection windows."""
    return (every_days(s) - 1) * 24


def search_on(s):
    return (s or {}).get("active") is not False


def run_counts(r):
    return not (r.get("skipped") is True or SKIP_NOTE.search(str(r.get("note") or "")))


def last_run(runs, sid, collector=None):
    best = None
    for r in runs or []:
        if r.get("searchId") != sid or (collector and r.get("collector") != collector) or not run_counts(r):
            continue
        if best is None or str(r.get("at") or "") > str(best.get("at") or ""):
            best = r
    return best


def due_info(sid, s, runs, collector, cfg, now=None):
    now = now or datetime.now(timezone.utc)
    n = every_days(s)
    out = {"on": search_on(s), "every": n, "due": False, "why": "", "last": None, "nextDay": None}
    if not out["on"]:
        out["why"] = "off"
        return out
    last = last_run(runs, sid, collector)
    if not last:
        out.update(due=True, why="first run" if not collector else f"no {collector} run of it yet")
        req = run_request(s, None, cfg, now)
        if req["open"]:
            out["asked"] = req["at"]
            out["why"] += f"; Run now asked {req['when']}"
        return out
    out["last"] = last.get("at")
    since = s.get("activeSince")
    d0, today = search_day(last.get("at"), cfg), search_day(now, cfg)
    nxt = d0 + timedelta(days=n) if d0 else today
    out["nextDay"] = nxt.isoformat() if nxt else None
    every = "every day" if n == 1 else f"every {n} days"
    t = parse_iso(last.get("at"))
    when = to_local(t, cfg["tz"]).strftime("%a %b %d %I:%M %p").replace(" 0", " ") if t else "?"
    req = run_request(s, last, cfg, now)
    if req["open"]:
        out["asked"] = req["at"]
    also = f"; Run now asked {req['when']}" if req["open"] else ""
    if since and str(last.get("at") or "") < str(since):
        out.update(due=True, why=f"turned on since its last run ({when})" + also)
    elif today and nxt and today >= nxt:
        out.update(due=True, why=f"{every}, last run {when}" + also)
    elif req["open"] and not req["wait"]:
        out.update(due=True, why=f"Run now asked {req['when']}; last run {when}")
    else:
        out["why"] = f"{every}, last run {when}; next due {nxt:%a %b %d} from {cfg['dayStart'] % 12 or 12} {'pm' if cfg['dayStart'] >= 12 else 'am'}".replace(" 0", " ")
        if req["open"]:
            out["why"] += f"; Run now asked {req['when']} waits until {req['wait']} ({cfg['reqGapH']:g} h after that run)"
    return out


def run_request(s, last, cfg, now=None):
    """Cameron's Run now request on a search, as one collector sees it (v2.10). `last` is that collector's last
    counted run of the search. open: the request is newer than that run and under reqOpenH hours old. wait: the
    local time it becomes due when the last run is under reqGapH hours old, else "". Same as runRequest() in
    index.html."""
    now = now or datetime.now(timezone.utc)
    out = {"at": None, "open": False, "wait": "", "when": ""}
    at = parse_iso((s or {}).get("runRequest"))
    if not at or at > now + timedelta(minutes=10) or (now - at).total_seconds() > cfg["reqOpenH"] * 3600:
        return out
    lt = parse_iso((last or {}).get("at"))
    if lt and lt >= at:
        return out
    fmt = lambda t: to_local(t, cfg["tz"]).strftime("%a %b %d %I:%M %p").replace(" 0", " ")
    out.update(at=(s or {}).get("runRequest"), open=True, when=fmt(at))
    if lt and (now - lt).total_seconds() < cfg["reqGapH"] * 3600:
        out["wait"] = fmt(lt + timedelta(hours=cfg["reqGapH"]))
    return out


# Starting a collector for a Run now request (v2.16). The page can only save a request, so the data repo's "Run now"
# GitHub workflow runs tools/run_now.py on every change to searches.json or heartbeat.json, and that starts the cloud
# collector. The PC collector's scheduled task has no start key, so a cloud run starts it: `ds starts` at the top of
# every cloud run says when to. heartbeat.json keeps both starts (op_started). A request starts each collector at most
# once: a start newer than the request, even a failed one, covers it. The one second try is a later cloud run's, for a
# PC start that failed or was never made. Nothing starts while that collector looks busy (started, or due by its
# schedule, under START_BUSY minutes ago with no check-in since) or within START_SOON minutes of its next scheduled
# run, which will take the request itself. A request made while a run is going is looked at again when it checks in.
START_BUSY = 45
START_SOON = 8


def slot_gaps(collector, cfg, now=None):
    """Minutes since the collector's last scheduled run time and until its next one, or (None, None)."""
    loc = to_local(now or datetime.now(timezone.utc), cfg["tz"])
    cur, mins = loc.hour * 60 + loc.minute + loc.second / 60, []
    for t in cfg["runs"].get(collector) or []:
        m = re.match(r"(\d{1,2}):(\d{2})$", str(t).strip())
        if m:
            mins.append(int(m.group(1)) * 60 + int(m.group(2)))
    if not mins:
        return None, None
    return min((cur - m) % 1440 for m in mins), min((m - cur) % 1440 for m in mins)


def busy_why(c, cfg, hb, now):
    """Why collector c shouldn't be started this minute (a run is going, or its scheduled one is about to), or ""."""
    st0, b = hb.get(c + "Start") or {}, hb.get(c) or {}
    beat = parse_iso(b.get("at"))
    since, until = slot_gaps(c, cfg, now)
    begun = [t for t in (parse_iso(st0.get("at")) if st0.get("ok") else None,
                         now - timedelta(minutes=since) if since is not None else None,
                         parse_iso(b.get("startedAt")) if b.get("result") == "running" else None) if t]
    last = max(begun) if begun else None
    if last and (now - last).total_seconds() < START_BUSY * 60 and not (beat and beat >= last and b.get("result") != "running"):
        return "a run looks to be going already; this is looked at again when it checks in"
    if until is not None and until <= START_SOON:
        return f"its scheduled run starts in {until:.0f} min and takes the request"
    return ""


def start_plan(st, now=None, who=None):
    """{collector: {"start": bool, "searches": [...], "why": str, "busy": str}} for the open Run now requests. `who` is
    "cloud" when a cloud run asks: it is the one that starts the PC, so a PC start that was only asked for (ok null) or
    that failed is still to do."""
    now = now or datetime.now(timezone.utc)
    cfg, runs, hb, sites, out = schedule_cfg(st.rules()), st.runs(), st.heartbeat(), st.sites(), {}
    for c in ("cloud", "pc"):
        ask, waits = {}, []
        for sid, s in st.searches().items():
            if c == "pc" and not any((sites.get(x) or {}).get("how") == "pc" for x in s.get("sources") or []):
                continue  # the PC has no site to read for it
            i = due_info(sid, s, runs, c, cfg, now)
            if i.get("asked"):
                if i["due"]:
                    ask[sid] = parse_iso(i["asked"])
                else:
                    waits.append(sid)
        x = out[c] = {"start": False, "searches": sorted(ask), "why": "", "busy": busy_why(c, cfg, hb, now)}
        if not ask:
            x["why"] = (f"ran {', '.join(waits)} under {cfg['reqGapH']:g} hours ago" if waits else "no Run now request is waiting")
            continue
        st0 = hb.get(c + "Start") or {}
        started = parse_iso(st0.get("at"))
        if who == "cloud" and c == "pc" and st0.get("ok") is not True:
            started = None
        ask = {sid: t for sid, t in ask.items() if not started or t > started}
        if not ask:
            x["why"] = "already started for this request"
            continue
        x["searches"] = sorted(ask)
        x.update(start=not x["busy"], why=x["busy"] or "Run now asked")
    return out


def cmd_starts(st, argv):
    plan = start_plan(st, who=COLLECTOR)
    if COLLECTOR == "cloud":
        plan.pop("cloud")  # this run is the cloud one
    if "--json" in argv:
        print(json.dumps(plan, indent=1))
        return
    for c, x in plan.items():
        print(f"{c:5} " + ("START" if x["start"] else "no") + f": {x['why']}" + (f" ({', '.join(x['searches'])})" if x["searches"] else ""))


def cmd_started(st, argv):
    if COLLECTOR == "pc":
        die("started: a cloud run or the chat starts the PC run, never the PC collector")
    if argv[:1] != ["pc"] or argv[1:2] not in (["ok"], ["failed"]):
        die('usage: ds started pc <ok|failed> ["reason"]')
    note = " ".join(argv[2:]).strip()
    if argv[1] == "failed" and not note:
        die('started: say why it failed: ds started pc failed "<reason>"')
    x = start_plan(st, who="cloud")["pc"]
    if not x["searches"] or x["why"] == "already started for this request":
        die("started: no Run now request is waiting for a PC start")
    record(st, "started", {"collector": "pc", "start": {"ok": argv[1] == "ok", "note": note, "searches": x["searches"]}})


def cmd_runnow(st, argv):
    """v2.16.1: Cameron wrote "run now" in the chat. Stamps the same request the page's button does."""
    if COLLECTOR:
        die("runnow: Run now is Cameron's; collectors never ask for a run")
    ss = st.searches()
    for sid in argv:
        if sid not in ss:
            die(f"runnow: no search {sid}")
        if not search_on(ss[sid]):
            die(f"runnow: {sid} is off; an off search never runs")
    ids = argv or [sid for sid, s in ss.items() if search_on(s)]
    if not ids:
        die("runnow: every search is off")
    at = now_iso()
    for sid in ids:
        record(st, "search", {"id": sid, "patch": {"runRequest": at}})
    cmd_starts(st, [])


def run_plan(st, who=None, fresh=False):
    """This run's due searches for collector `who` (default: this collector). Worked out on the run's first
    `ds summary` or `ds due` and kept in .ds-due for PLAN_HOURS; a build chat (no collector) gets it unsaved."""
    who = who or COLLECTOR
    p = st.path(PLAN)
    if who and who == COLLECTOR and not fresh and os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                plan = json.load(f)
            if plan.get("collector") == who and hours_since(plan.get("at") or "") < PLAN_HOURS:
                return plan
        except Exception:
            pass
    cfg = schedule_cfg(st.rules())
    runs = st.runs()
    info = {sid: due_info(sid, s, runs, who, cfg) for sid, s in st.searches().items()}
    plan = {"at": now_iso(), "collector": who, "due": [sid for sid, i in info.items() if i["due"]], "info": info}
    if who and who == COLLECTOR:
        with open(p, "w", encoding="utf-8") as f:
            json.dump(plan, f, indent=1)
    return plan


def scope_route(st, collector, site, route):
    """A route covers only the searches this run read (v2.7): with no `searches`, ds fills in this run's due
    searches that use the site whenever that is not all of them; a given list keeps only due searches. So a
    search that is off or not due today never looks read, and its listings don't drift to probably gone."""
    plan = run_plan(st, collector)
    users = [sid for sid, s in st.searches().items() if site in (s.get("sources") or [])]
    if isinstance(route.get("searches"), list):
        route["searches"] = [x for x in route["searches"] if x in plan["due"]]
    elif users:
        due_users = [x for x in users if x in plan["due"]]
        if set(due_users) != set(users):
            route["searches"] = due_users
    return route


def schedule_line(sid, s, info):
    if not info["on"]:
        return "OFF"
    every = "every day" if info["every"] == 1 else f"every {info['every']} days"
    return f"on, {every}, " + ("DUE this run (" + info["why"] + ")" if info["due"] else "not due (" + info["why"] + ")")


# ---------------------------------------------------------------- mutations (each is replayable)
CONFIRMED = "Confirmed by Cameron"


def clean_posted(v, at):
    """v1.14 postedAt: when the ad says it was listed. A date alone counts as noon UTC that day (the same day in
    Denver); anything unreadable or more than a day ahead of now is dropped."""
    if not v:
        return None
    t = str(v).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        t += "T12:00:00Z"
    d, now = parse_iso(t), parse_iso(at)
    if d is None or (now is not None and (d - now).total_seconds() > 86400):
        return None
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- live test (v2.12.1, rules v1.15)
# Dec 17 2026: 11 sold SidelineSwap pairs reached the page because sold pages still say "Quantity 1 available" and
# show a delivery estimate, and a run read those as live. Now every upsert of an ad the collector opened (it sets
# lastChecked, or verified true) must say which buy or contact control it saw on the ad ("live"), and ds.py checks
# that against rules.json liveCheck: never a sold sign, never a line sold pages show too, and for a site with a
# strict list, one of that site's controls. Rules without liveCheck turn the test off.
LIVE_FILLER = {"button", "buttons", "link", "links", "shown", "shows", "showing", "visible", "present", "seen", "page",
               "the", "a", "an", "is", "are", "yes", "and", "or", "with", "in", "on", "item", "block", "still",
               "listed", "listing", "text", "ad", "says", "has", "there", "it"}


def live_cfg(rules):
    lc = (rules or {}).get("liveCheck")
    return lc if isinstance(lc, dict) else None


def _phrase_re(p):
    return re.compile(r"(?<![a-z0-9])" + re.escape(str(p).lower().strip()) + r"(?![a-z0-9])")


def live_problem(cfg, site, live):
    """None when `live` (the control the collector quoted from the ad) passes, else what is wrong with it."""
    sc = (cfg.get("sites") or {}).get(site) or {}
    text = re.sub(r"\s+", " ", str(live or "")).strip().lower()
    if not text:
        return "no live sign"
    for w in cfg.get("staleWords") or []:
        if _phrase_re(w).search(text):
            return f'"{live}" is not a fresh read (a stored copy proves nothing about today)'
    for w in list(sc.get("gone") or []) + list(cfg.get("goneWords") or []):
        if _phrase_re(w).search(text):
            return f'"{live}" is a sold or gone sign ("{w}")'
    rest = text
    for p in sorted(list(sc.get("notLive") or []) + list(cfg.get("notLive") or []), key=lambda s: -len(str(s))):
        rest = _phrase_re(p).sub(" ", rest)
    words = [w for w in re.findall(r"[a-z0-9]+", rest) if w not in LIVE_FILLER and not w.isdigit()]
    if not words:
        return f'"{live}" is not a buy or contact control (quantity, delivery, shipping and pay-later lines show on sold pages too)'
    signs = sc.get("live") or []
    if sc.get("strict") and signs and not any(_phrase_re(s).search(rest) for s in signs):
        return f'"{live}" is not one of {site}\'s live signs'
    return None


def live_refusals(st, items):
    """Each opened ad in an upsert (lastChecked or verified true) that fails the live test, with what to do."""
    cfg = live_cfg(st.rules())
    if not cfg:
        return []
    L = None
    out = []
    for it in items if isinstance(items, list) else [items]:
        if not isinstance(it, dict) or not (it.get("lastChecked") or it.get("verified") is True or "live" in it):
            continue
        site = it.get("source")
        if not site:
            L = L if L is not None else st.all_listings()
            site = (L.get(it.get("id")) or {}).get("source")
        why = live_problem(cfg, site, it.get("live"))
        if why:
            sc = (cfg.get("sites") or {}).get(site) or {}
            gone = ", ".join(list(sc.get("gone") or []) + ["sold", "ended", "removed", "no longer available"])
            sign = ("one of " + ", ".join(sc.get("live")) if sc.get("live") else "the button or link that buys it or contacts the seller")
            out.append(f"{it.get('id')}: {why}. LIVE TEST: if the ad shows {gone}, use ds gone instead. Otherwise send "
                       f"\"live\" with {sign}, quoted from the ad. If you didn't open the ad this run, leave out "
                       f"lastChecked and verified.")
    return out


def op_upsert(st, items, at):
    if isinstance(items, dict):
        items = [items]
    pasted = st.pasted()
    changed = 0
    for inc in items:
        if inc.get("yearSpan") and not clean_span(inc["yearSpan"]):
            die(f"upsert {inc.get('id')}: yearSpan must be [first year, last year], e.g. [2024, 2025] or [2023, 2023]")
    for inc in items:
        if COLLECTOR == "cloud":  # v2.17: only the PC looks at photos
            inc = {k: v for k, v in inc.items() if k not in ("yearSpan", "yearLook")}
        elif inc.get("yearSpan"):
            inc = dict(inc, yearSpan=clean_span(inc["yearSpan"]))
        inc = {k: v for k, v in inc.items() if k not in ("status", "specsAuto", "liveSign", "liveAt", "bootFit")}  # status is Cameron's; the rest ds.py's
        live = inc.pop("live", None)  # v2.12.1: the live sign (checked in dispatch before it was recorded)
        # v1.14: the listed date is kept only when readable; a card photo only as an https link.
        if "postedAt" in inc:
            inc["postedAt"] = clean_posted(inc["postedAt"], at)
        if "cardPhoto" in inc and not (isinstance(inc["cardPhoto"], str) and inc["cardPhoto"].startswith("https://")):
            inc["cardPhoto"] = None
        inc_specs = inc.pop("specs", None)
        lid = inc.pop("id", None)
        if not lid:
            die("upsert: every listing needs an id")
        rel, m = st.find(lid)
        # v2.9: for a table search the fair price comes from the table (stamp_fair below), never from a collector.
        if fair_rows(st.searches().get((m[lid] if m is not None else inc).get("searchId"))):
            for k in REF_KEYS:
                inc.pop(k, None)
        if m is None:
            for f in ("searchId", "source", "url", "title"):
                if not inc.get(f):
                    die(f"upsert {lid}: a new listing needs {f}")
            if inc["searchId"] not in st.searches():
                die(f"upsert {lid}: unknown searchId {inc['searchId']}")
            rel = f"listings/{inc['searchId']}.json"
            m = st.read(rel, {}) or {}
            new = {k: v for k, v in inc.items() if v is not None or k not in ("postedAt", "cardPhoto")}
            new.setdefault("foundAt", at)
            new.setdefault("lastSeen", at)
            new.setdefault("priceHistory", [])
            if lid in pasted:
                p = pasted[lid]
                new.setdefault("pasted", p.get("pasted"))
                new.setdefault("via", "paste")
            m[lid] = new
        else:
            cur = m[lid]
            locked = CONFIRMED in str(cur.get("note") or "")
            old_price = num(cur.get("price"))
            new_price = num(inc.get("price"))
            if new_price is not None and old_price is not None and new_price != old_price:
                hist = list(cur.get("priceHistory") or [])
                hist.append({"price": cur.get("price"), "at": at})
                cur["priceHistory"] = hist
                cur["priceChangedAt"] = at
            for k, v in inc.items():
                if v is None:
                    continue
                if k == "foundAt" and cur.get("foundAt"):
                    cur["foundAt"] = min(cur["foundAt"], v)
                    continue
                if k == "postedAt" and cur.get("postedAt"):  # v1.14: the earliest listed date wins (reposts don't reset it)
                    cur["postedAt"] = min(cur["postedAt"], v)
                    continue
                if locked and k in ("miles", "titleStatus", "note"):
                    continue
                if k == "check" and CONFIRMED.lower() in str((cur.get("check") or {}).get("summary") or "").lower():
                    continue
                if k == "priceHistory":
                    continue
                cur[k] = v
            if "lastSeen" not in inc:
                cur["lastSeen"] = at
        # v2.6 specs: what a collector sends wins key by key and leaves specsAuto; ds.py fills the rest from the title.
        cur = m[lid]
        if isinstance(inc_specs, dict):
            sp, auto = dict(cur.get("specs") or {}), set(cur.get("specsAuto") or [])
            for k, v in inc_specs.items():
                if v is None:
                    continue
                sp[k] = v
                auto.discard(k)
            if inc_specs.get("waistMm") is not None and "waistFrom" not in inc_specs and "waistFrom" in auto:
                sp.pop("waistFrom", None)
                auto.discard("waistFrom")
            cur["specs"] = sp
            if auto:
                cur["specsAuto"] = sorted(auto)
            else:
                cur.pop("specsAuto", None)
        if live:
            cur["liveSign"] = re.sub(r"\s+", " ", str(live)).strip()[:80]
            cur["liveAt"] = at
        fill_specs(cur, st.searches().get(cur.get("searchId")))
        if not cur.get("yearSpan"):  # an empty yearSpan takes a wrong one off again
            cur.pop("yearSpan", None)
        stamp_fair(cur, st.searches().get(cur.get("searchId")))
        stamp_boot(cur, st.searches().get(cur.get("searchId")))
        # v2.14: a stored ad re-filed under another search (ds match now puts its model there, as when the Bent 100
        # moved to Tree & Mogul in list r3) moves to that search's file, so the file and searchId never disagree.
        home_rel = f"listings/{cur.get('searchId')}.json"
        if cur.get("searchId") in st.searches() and rel != home_rel:
            del m[lid]
            st.write(rel, m)
            rel, m = home_rel, (st.read(home_rel, {}) or {})
            m[lid] = cur
        st.write(rel, m)
        if lid in pasted:
            del pasted[lid]
            st.write("pasted.json", pasted)
        changed += 1
    return f"{changed} listing(s) stored"


def check_problem(st, lid, chk):
    """v2.17: why `ds check` must refuse a check, or None. In a kind with a condition scale (skis) the PC's photo check
    (level 2 or more, passed or caution) carries the pair's condition."""
    rel, m = st.find(lid)
    if m is None or not isinstance(chk, dict):
        return None
    cur = m[lid].get("check") or {}
    s = st.searches().get(m[lid].get("searchId")) or {}
    cfg = cond_cfg(s)
    if not cfg or CONFIRMED.lower() in str(cur.get("summary") or "").lower():
        return None
    if chk.get("condition") is not None:
        return clean_condition(chk["condition"], cfg)[1]
    if COLLECTOR == "pc" and int(num(chk.get("level")) or 0) >= 2 and chk.get("status") in ("passed", "caution"):
        return ("a photo check in this search carries the condition the photos show: "
                '"condition": {"grade": "' + "|".join(_keyed(cfg.get("grades"))) + '", "seen": {"'
                + '": "...", "'.join(_keyed(cfg.get("parts"))) + '": "..."}, "damage": []} (rules.json LEGITIMACY CHECK, Check 2 f)')
    return None


def op_check(st, lid, chk, at):
    rel, m = st.find(lid)
    if m is None:
        die(f"check: no listing {lid}")
    cur = m[lid].get("check") or {}
    if CONFIRMED.lower() in str(cur.get("summary") or "").lower():
        return f"{lid}: check confirmed by Cameron, left alone"
    if chk.get("status") not in ("passed", "caution", "failed", "pending"):
        die("check: status must be passed, caution, failed or pending")
    chk.setdefault("at", at)
    if COLLECTOR:
        chk.setdefault("by", COLLECTOR)
    # v2.17: the condition the photos show. A check that doesn't rate it (the cloud's, after a price change) keeps the
    # last rating; a grade that blocks (serious damage, or photos too poor to tell) can't pass.
    s, extra = st.searches().get(m[lid].get("searchId")) or {}, ""
    cfg = cond_cfg(s)
    if cfg:
        if chk.get("condition") is not None:
            c, bad = clean_condition(chk["condition"], cfg)
            if bad:
                die(f"check {lid}: {bad}")
            c.setdefault("at", chk["at"])
            chk["condition"] = c
        elif cur.get("condition"):
            chk["condition"] = cur["condition"]
        c = cond_of({"check": chk}, s)
        if c["grade"] and c["blocks"]:
            flag = f"Damaged: {damage_text(c['damage'], cfg)}" if c["damage"] else "Condition not clear from the photos"
            chk["flags"] = [flag] + [f for f in chk.get("flags") or [] if f != flag]
            if chk["status"] == "passed":
                chk["status"], extra = "caution", f"; {flag}, so it can't pass"
        if c["grade"]:
            extra = f"; {c['say'].lower()}" + extra
    else:
        chk.pop("condition", None)
    m[lid]["check"] = chk
    st.write(rel, m)
    return f"{lid}: check {chk['status']} (level {chk.get('level')}){extra}"


def op_gone(st, lid, note, at):
    rel, m = st.find(lid)
    if m is None:
        die(f"gone: no listing {lid}")
    m[lid].update({"gone": True, "goneAt": at, "lastChecked": at})
    if note:
        m[lid]["note"] = note
    st.write(rel, m)
    return f"{lid}: marked gone"


def op_alerted(st, lid, when, at):
    rel, m = st.find(lid)
    if m is None:
        die(f"alerted: no listing {lid}")
    m[lid]["alertedAt"] = when or at
    st.write(rel, m)
    return f"{lid}: alertedAt {m[lid]['alertedAt']}"


ROUTE_STATES = {"ok", "partial", "auth", "blocked", "error", "setup", "off"}


def op_route(st, collector, site, route, at):
    if collector not in ("cloud", "pc"):
        die("route: collector must be cloud or pc")
    if COLLECTOR and collector != COLLECTOR:
        die(f"route: you are the {COLLECTOR} collector; you may only write the {COLLECTOR} route")
    if route.get("state") not in ROUTE_STATES:
        die("route: state must be one of " + ", ".join(sorted(ROUTE_STATES)))
    if "searches" in route and not (isinstance(route["searches"], list) and all(isinstance(x, str) for x in route["searches"])):
        die("route: searches must be a list of search ids (leave it out when the read covered every search)")
    sites = st.sites()
    s = sites.setdefault(site, {})
    prev = s.get(collector) or {}
    route.setdefault("at", at)
    state = route["state"]
    # failStreak: runs in a row that were not "ok" (an "off" route is not in use, so it resets).
    # blockStreak (v2.3): blocks in a row; an ok or partial read ends it, other states leave it as it was.
    # Only blocks set a pause: numbers.blockPauseHours x 2^(blockStreak - 1), capped at blockPauseMaxHours.
    # A route rewritten while its pause is still running keeps the pause (the run skipped the site).
    prev_pause = prev.get("pausedUntil")
    t_at, t_pause = parse_iso(route["at"]), parse_iso(prev_pause)
    pause_running = bool(t_at and t_pause and t_pause > t_at)
    if state == "ok":
        route.setdefault("lastOk", at)
        route.setdefault("failStreak", 0)
        route.setdefault("blockStreak", 0)
    else:
        route.setdefault("lastOk", prev.get("lastOk"))
        route.setdefault("failStreak", 0 if state == "off" else int(prev.get("failStreak") or 0) + 1)
        if state in ("partial", "off"):
            route.setdefault("blockStreak", 0)
        elif state == "blocked" and not pause_running:
            nums = st.rules().get("numbers", {})
            bs = route.setdefault("blockStreak", int(prev.get("blockStreak") or 0) + 1)
            if "pausedUntil" not in route and t_at:
                hours = min(float(nums.get("blockPauseHours", 24)) * 2 ** (max(int(bs), 1) - 1), float(nums.get("blockPauseMaxHours", 168)))
                route["pausedUntil"] = (t_at + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            route.setdefault("blockStreak", int(prev.get("blockStreak") or (1 if pause_running else 0)))
            if pause_running:
                route.setdefault("pausedUntil", prev_pause)
    # Known issue 9c (v2.1): a cloud site whose pages stay refused even when opened from a search result
    # for 3 runs in a row gets flagged for a move to the PC. Cameron or a build chat changes `how`.
    if collector == "cloud" and route.get("errorKind") == "refused":
        route["refusedStreak"] = int(prev.get("refusedStreak") or 0) + 1
        if route["refusedStreak"] >= 3:
            route["movePc"] = True
    else:
        route.pop("refusedStreak", None)
        route.pop("movePc", None)
    s[collector] = route
    st.write("sites.json", sites)
    return f"{site}: {collector} route {route['state']}"


def op_site(st, site, facts, at):
    if not re.fullmatch(r"[a-z0-9]+", site):
        die("site: id must be lowercase letters and digits")
    sites = st.sites()
    s = sites.setdefault(site, {})
    for k, v in facts.items():
        if k in ("cloud", "pc"):
            die("site: write routes with ds.py route")
        s[k] = v
    st.write("sites.json", sites)
    return f"{site}: facts saved"


def op_search(st, sid, patch, at):
    ss = st.searches()
    if sid not in ss:
        die(f"search: no search {sid} (collectors never create searches)")
    for k in ("id", "createdAt"):
        patch.pop(k, None)
    ss[sid].update(patch)
    ss[sid]["updatedAt"] = at
    st.write("searches.json", ss)
    return f"{sid}: updated {', '.join(sorted(patch))}"


def op_run(st, run, at):
    for f in ("searchId", "collector", "newCount", "note"):
        if f not in run:
            die(f"run: missing {f}")
    run.setdefault("at", at)
    run.setdefault("emailed", False)
    # v2.13: a table search's run record names the fair-price list it ran on.
    if fair_rows(st.searches().get(run["searchId"])) and FAIR_VERSION:
        run.setdefault("listVersion", FAIR_VERSION)
    # v2.7: a run that didn't search (PC offline, rules unreadable) is marked skipped, so the search stays due.
    if SKIP_NOTE.search(str(run.get("note") or "")):
        run.setdefault("skipped", True)
    stamp = run["at"][:16].replace(":", "")
    run.setdefault("id", f"{stamp}-{run['searchId']}-{run['collector']}")
    runs = [r for r in st.runs() if r.get("id") != run["id"]]
    runs.append(run)
    runs.sort(key=lambda r: r.get("at", ""), reverse=True)
    keep = int(st.rules().get("numbers", {}).get("runsKeep", 300))
    st.write("runs.json", runs[:keep])
    return f"run {run['id']} recorded"


def op_specs(st, sid, at):
    """Fill specs from titles for every listing of a kind with a title parser (all such searches, or one)."""
    ss = st.searches()
    if sid and sid not in ss:
        die(f"specs: no search {sid}")
    n = 0
    for s_id, s in ss.items():
        if (sid and s_id != sid) or not kind_of(s).get("parse"):
            continue
        rel = f"listings/{s_id}.json"
        m = st.read(rel, {}) or {}
        changed = sum(1 for l in m.values() if (fill_specs(l, s) | stamp_fair(l, s) | stamp_boot(l, s)))
        if changed:
            st.write(rel, m)
        n += changed
    return f"specs filled from titles on {n} listing(s)"


def restamp(st):
    """Fill specs, stamp the table's price and save the boot & binding check on every listing of every table search
    and every ski search. Returns how many changed."""
    n = 0
    for s_id, s in st.searches().items():
        if not fair_rows(s) and kind_key(s) != "skis":
            continue
        rel = f"listings/{s_id}.json"
        m = st.read(rel, None)
        if not m:
            continue
        changed = sum(1 for l in m.values() if (fill_specs(l, s) | stamp_fair(l, s) | stamp_boot(l, s)))
        if changed:
            st.write(rel, m)
        n += changed
    return n


def op_prices(st, table, at):
    """v2.9: replace the fair-price table (a build chat's CSV import) when one is given, then re-price every
    listing of a table search from it. Collectors never run this."""
    if table is not None:
        if not isinstance(table, dict) or not isinstance(table.get("rows"), list):
            die("prices: the table must be an object with a rows list")
        st.write(FAIR, table)
    set_fair(st.fair())
    n = restamp(st)
    labels = 0
    if table is not None:
        # v2.13: a table search's keywords field is only a label; it is rewritten from the table on every import so
        # it can never name a model that left the list.
        ss = st.searches()
        for sid, x in ss.items():
            rows = fair_rows(x)
            want = ", ".join(fair_queries(rows)) if rows else None
            if want and x.get("keywords") != want:
                x["keywords"] = want
                x["updatedAt"] = at
                labels += 1
        if labels:
            st.write("searches.json", ss)
    return ((f"fair-price table saved ({len(FAIR_ROWS)} rows, list {FAIR_VERSION or 'with no version'}); " if table is not None else "")
            + f"{n} listing(s) re-priced" + (f"; {labels} search label(s) rewritten from the table" if labels else ""))


def op_boot(st, at):
    """v2.18: check every ski listing again against the boot and the binding table as rules.json has them now."""
    return f"{restamp(st)} listing(s) re-checked against the boot & binding table"


def op_unpaste(st, lid, at):
    p = st.pasted()
    if lid in p:
        del p[lid]
        st.write("pasted.json", p)
        return f"{lid}: removed from pasted"
    return f"{lid}: not in pasted"


def op_beat(st, collector, beat, at):
    """v2.8: a collector's check-in. One entry per collector in heartbeat.json, replaced by each check-in, so the
    page can show when each collector last ran and what came of it even when nothing was due (no run records)."""
    if collector not in ("cloud", "pc"):
        die("beat: collector must be cloud or pc")
    if beat.get("result") not in BEAT_RESULTS:
        die("beat: result must be one of " + ", ".join(BEAT_RESULTS))
    hb = dict(st.heartbeat())
    b = dict(beat)
    b["at"] = at
    hb[collector] = b
    st.write(HEART, hb)
    return f"{collector} check-in recorded: {b['result']}" + (f" ({b.get('note')})" if b.get("note") else "")


def op_started(st, collector, start, at):
    """v2.16: what came of starting a collector for a Run now request: heartbeat.json cloudStart or pcStart {at, ok,
    note, searches}. ok null on pcStart means a cloud run was started to start the PC and hasn't said how it went. Kept
    apart from the check-ins, which each run replaces."""
    if collector not in ("cloud", "pc"):
        die("started: collector must be cloud or pc")
    hb, ok = dict(st.heartbeat()), start.get("ok")
    hb[collector + "Start"] = {"at": at, "ok": None if ok is None else bool(ok), "note": str(start.get("note") or "")[:300],
                               "searches": list(start.get("searches") or [])}
    st.write(HEART, hb)
    return f"{collector} start recorded: " + ("ok" if ok else "asked for" if ok is None else f"failed ({start.get('note')})")


OPS_FN = {
    "upsert": lambda st, a, at: op_upsert(st, a["items"], at),
    "check": lambda st, a, at: op_check(st, a["id"], a["check"], at),
    "gone": lambda st, a, at: op_gone(st, a["id"], a.get("note"), at),
    "alerted": lambda st, a, at: op_alerted(st, a["id"], a.get("when"), at),
    "watchsent": lambda st, a, at: op_watchsent(st, a["ids"], at),
    "route": lambda st, a, at: op_route(st, a["collector"], a["site"], a["route"], at),
    "site": lambda st, a, at: op_site(st, a["site"], a["facts"], at),
    "search": lambda st, a, at: op_search(st, a["id"], a["patch"], at),
    "run": lambda st, a, at: op_run(st, a["run"], at),
    "unpaste": lambda st, a, at: op_unpaste(st, a["id"], at),
    "specs": lambda st, a, at: op_specs(st, a.get("id"), at),
    "prices": lambda st, a, at: op_prices(st, a.get("table"), at),
    "boot": lambda st, a, at: op_boot(st, at),
    "beat": lambda st, a, at: op_beat(st, a["collector"], a["beat"], at),
    "started": lambda st, a, at: op_started(st, a["collector"], a["start"], at),
}


def record(st, name, args):
    at = now_iso()
    msg = OPS_FN[name](st, json.loads(json.dumps(args)), at)
    with open(st.path(OPS), "a", encoding="utf-8") as f:
        f.write(json.dumps({"op": name, "args": args, "at": at}) + "\n")
    print(msg)


def pending_ops(st):
    p = st.path(OPS)
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def make_beat(st, result=None, note=None):
    """This run's check-in: when it started (the run's first ds summary or ds due), what was due, the run records
    it wrote, and the result. With no result given: worked when it wrote counted run records, skipped when every
    record it wrote was skipped (PC offline, rules unreadable), nothing-due when nothing was due."""
    plan = run_plan(st)
    mine = [r for r in st.runs() if r.get("collector") == COLLECTOR and str(r.get("at") or "") >= str(plan.get("at") or "")]
    if result is None:
        if any(run_counts(r) for r in mine):
            result = "worked"
        elif mine:
            result = "skipped"
        elif not plan["due"]:
            result = "nothing-due"
        else:
            die("beat: searches were due (" + ", ".join(plan["due"]) + ") but this run wrote no run records. "
                "Write them first, or say the result: ds beat worked|skipped \"<note>\"")
    if result not in BEAT_RESULTS:
        die("beat: result must be worked, nothing-due or skipped")
    if not note:
        note = {"worked": "Searched " + ", ".join(plan["due"]) if plan["due"] else "Worked",
                "nothing-due": "Nothing due this run", "skipped": next((str(r.get("note")) for r in mine), "Run skipped"),
                "running": "Run in progress"}[result]
    b = {"startedAt": plan.get("at"), "result": result, "note": str(note)[:300], "due": list(plan["due"]),
         "runs": len(mine), "rules": str(st.rules().get("version") or "")}
    nd = {sid: i.get("why") or "not due" for sid, i in (plan.get("info") or {}).items() if not i.get("due")}
    if nd:
        b["notDue"] = nd
    return b


def cmd_beat(st, argv):
    if COLLECTOR not in ("cloud", "pc"):
        die("beat: only a collector run checks in (dealscout-data/.ds-collector says cloud or pc)")
    result = argv[0] if argv and argv[0] in BEAT_RESULTS[:3] else None
    rest = argv[1:] if result else argv
    record(st, "beat", {"collector": COLLECTOR, "beat": make_beat(st, result, " ".join(rest).strip() or None)})


# ---------------------------------------------------------------- git
def git(st, *args, check=True):
    r = subprocess.run(["git", "-C", st.root] + list(args), capture_output=True, text=True)
    if check and r.returncode != 0:
        die(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r


def ensure_ignore(st):
    gi = st.path(".gitignore")
    lines = open(gi).read().splitlines() if os.path.exists(gi) else []
    for want in (OPS, REPLAY, "*.tmp", ".ds-collector", PLAN):
        if want not in lines:
            lines.append(want)
    with open(gi, "w") as f:
        f.write("\n".join(lines) + "\n")


def replay(st, ops):
    """Put origin/main in place and re-apply every recorded change on top. A change that no longer
    applies (its listing or search was removed meanwhile) is skipped and reported; it never stops the
    replay halfway. The .ds-replay marker exists only while this runs, so a run that dies in here is
    redone from the start by the next commit instead of pushing a half-replayed copy."""
    with open(st.path(REPLAY), "w") as f:
        f.write(now_iso() + "\n")
    git(st, "reset", "-q", "--hard", "origin/main")
    st.reset_cache()
    set_kinds(st.rules())
    set_fair(st.fair())
    set_boot(st.rules())
    skipped = []
    for o in ops:
        try:
            OPS_FN[o["op"]](st, json.loads(json.dumps(o["args"])), o["at"])
        except (SystemExit, Exception) as e:  # die() raises SystemExit
            skipped.append(f"{o['op']} {json.dumps(o['args'], ensure_ascii=False)[:100]}")
            if not isinstance(e, SystemExit):
                print(f"ds.py: {o['op']} failed on replay: {e}", file=sys.stderr)
    ensure_ignore(st)
    os.remove(st.path(REPLAY))
    for x in skipped:
        print("ds.py: skipped, no longer applies: " + x, file=sys.stderr)
    return skipped


def commit(st, message):
    ops = pending_ops(st)
    if not ops:
        print("nothing to commit")
        return
    # v2.8: a collector's save partway through a run also checks in as "running", unless this run's final
    # check-in (ds beat) is already recorded, so the page shows a run that is going or one that stopped partway.
    if COLLECTOR in ("cloud", "pc") and not any(o.get("op") == "beat" for o in ops):
        hb = st.heartbeat().get(COLLECTOR) or {}
        plan = run_plan(st)
        if not (hb.get("startedAt") == plan.get("at") and hb.get("result") != "running"):
            b = make_beat(st, "running", f"Run in progress: saved {len(ops)} change(s) ({message[:80]})")
            record(st, "beat", {"collector": COLLECTOR, "beat": b})
            ops = pending_ops(st)
    who = COLLECTOR or "build"
    git(st, "config", "user.name", f"Deal Scout {who}")
    git(st, "config", "user.email", "noreply@anthropic.com")
    skipped = []
    if os.path.exists(st.path(REPLAY)):
        print("ds.py: the last commit stopped partway through a replay; replaying again from origin/main", file=sys.stderr)
        skipped = replay(st, ops)
    ensure_ignore(st)
    msg = f"[{who}] {message}"
    for attempt in range(1, 7):
        git(st, "add", "-A")
        if git(st, "diff", "--cached", "--quiet", check=False).returncode != 0:
            git(st, "commit", "-q", "-m", msg)
        ahead = git(st, "rev-list", "--count", "origin/main..HEAD", check=False)
        if ahead.returncode == 0 and ahead.stdout.strip() == "0":
            os.remove(st.path(OPS))
            print(f"nothing new to push: {len(ops)} recorded change(s) already match origin/main"
                  + (f" ({len(skipped)} skipped)" if skipped else ""))
            return
        r = git(st, "push", "-q", "origin", "HEAD:main", check=False)
        landed = r.returncode == 0
        if not landed:
            # a push can report an error and still land; never replay twice
            git(st, "fetch", "-q", "--depth=50", "origin", "main", check=False)
            landed = git(st, "merge-base", "--is-ancestor", "HEAD", "origin/main", check=False).returncode == 0
        if landed:
            os.remove(st.path(OPS))
            print(f"pushed: {msg} ({len(ops) - len(skipped)} change(s)"
                  + (f", {len(skipped)} skipped" if skipped else "") + f", attempt {attempt})")
            return
        # someone pushed first: take their copy and replay our changes on top
        time.sleep(2 * attempt)
        git(st, "fetch", "-q", "--depth=50", "origin", "main")
        skipped = replay(st, ops)
    die("push still rejected after 6 tries; changes are kept in .ds-ops.jsonl, run ds.py commit again", 1)


def pull(st):
    if pending_ops(st):
        die("there are uncommitted changes; run ds.py commit first")
    git(st, "fetch", "-q", "--depth=50", "origin", "main")
    git(st, "reset", "-q", "--hard", "origin/main")
    print("up to date with origin/main")


# ---------------------------------------------------------------- reports
def money(x):
    v = num(x)
    return "-" if v is None else f"${v:,.0f}"


def line(l, sc=None):
    ck = l.get("check") or {}
    bits = [l["id"], money(l.get("price")), (l.get("title") or "")[:60], l.get("location") or "?"]
    if sc and sc.get("homeDist") is not None:
        bits.append(f"{sc['homeDist']} mi")
    if sc and sc.get("pct") is not None:
        bits.append(f"{sc['pct']*100:.0f}% under" if sc["pct"] >= 0 else f"{-sc['pct']*100:.0f}% over")
    if sc and sc.get("shipEst"):
        bits.append(f"+{money(sc['shipEst'])} ship est.")
    if sc and sc.get("bootAdd"):
        bits.append(f"+{money(sc['bootAdd'])} remount")
    ys = model_years(l)
    if l.get("refAlt"):
        bits.append(f"YEAR {years_text(ys).upper() if ys else 'UNKNOWN'} (priced as the older version; newer version fair {money(l['refAlt'])})")
    elif ys and ys["photo"]:
        bits.append("year " + years_text(ys))
    if sc and sc.get("compGap") is not None:
        bits.append(f"COMPS DIFFER (comp {money(l.get('compPrice'))} vs table {money(sc.get('ref'))})")
    sp = l.get("specs") or {}
    if sp:
        w = f"{sp['waistMm']}mm" + ("(model name)" if sp.get("waistFrom") == "model name" else "") if sp.get("waistMm") else "no waist"
        bits.append("[" + " ".join(str(x) for x in (f"{sp['lengthCm']}cm" if sp.get("lengthCm") else "no length", w,
                                                     sp.get("bindingType") or ("flat" if sp.get("bindings") == "none" else "binding?"))) + "]")
    bits.append(f"check {ck.get('status', 'none')}{('/L' + str(ck.get('level'))) if ck.get('level') else ''}")
    if isinstance(ck.get("condition"), dict) and ck["condition"].get("grade"):
        bits.append(f"condition {ck['condition']['grade']}" + (f" ({', '.join(ck['condition']['damage'])})" if ck["condition"].get("damage") else ""))
    if sc and sc.get("stale"):
        bits.append("BOOT CHECK STALE (run ds boot)" if sc.get("staleBoot") else "STAMP STALE (the list changed; run ds prices stamp)")
    if sc and sc.get("isDeal"):
        bits.append("DEAL, READY TO EMAIL" if sc.get("ready") else
                    "DEAL, NOT READY TO EMAIL (re-open the ad and send its live sign first)")
    elif sc and sc.get("reconfirm"):
        bits.append("price needs re-confirming")
    elif sc and sc.get("concern"):
        bits.append("caution (settled)")
    elif sc and sc.get("lead") and sc.get("holds"):
        bits.append(f"needs {'the L' + str(sc['needLevel']) + ' check and ' if not sc.get('checkPassed') else ''}"
                    f"{', '.join(HOLD_TEXT.get(h, h) for h in sc['holds'])} (HOLD: never a deal until known)")
    elif sc and sc.get("yearLead"):
        bits.append(f"needs L{sc['needLevel']} check and the model year (a deal only if it is the newer version)")
    elif sc and sc.get("lead"):
        bits.append(f"needs L{sc['needLevel']} check")
    if l.get("gone"):
        bits.append("GONE")
    elif sc and sc.get("probablyGone") is not None:
        bits.append(f"PROBABLY GONE (unseen {sc['probablyGone']} d)")
    elif sc and sc.get("outside"):
        bits.append("OUTSIDE SEARCH (" + ", ".join(sc["outside"]) + ")")
    if l.get("status") not in (None, "new"):
        bits.append(l["status"])
    if l.get("postedAt"):
        bits.append(f"listed {str(l['postedAt'])[:10]}")
    bits.append(f"seen {str(l.get('lastSeen') or '')[:16]}")
    return " | ".join(str(b) for b in bits)


def cmd_summary(st):
    r = st.rules()
    nums = r.get("numbers", {})
    L = st.all_listings()
    print(f"rules v{r.get('version')} · {len(st.searches())} searches · {len(L)} listings · {len(st.pasted())} pasted links")
    print_table_check(st)  # v2.13: the list version and any disagreement between the list, the searches and the stamps
    plans = {COLLECTOR: run_plan(st)} if COLLECTOR else {c: run_plan(st, c) for c in ("cloud", "pc")}
    for who, plan in plans.items():
        print(f"\nTHIS RUN ({who}): " + (f"due: {', '.join(plan['due'])}" if plan["due"] else "NOTHING DUE: no search is on and due for this collector (still check in: ds beat nothing-due, then ds commit)")
              + "  (ds due shows why; work only on due searches)")
    for sid, s in st.searches().items():
        mine = {k: v for k, v in L.items() if v.get("searchId") == sid}
        mk = market_for(s, sid, L, nums)
        sites = st.sites()
        live = [(l, score(l, s, mk, nums)) for l in mine.values() if not l.get("gone") and l.get("status") != "passed"]
        pg = [l for l, sc in live if probably_gone(l, sc, sites, nums) is not None]
        outs = [l for l, sc in live if probably_gone(l, sc, sites, nums) is None and outside_hidden(l, sc)]
        scored = [(l, sc) for l, sc in live if probably_gone(l, sc, sites, nums) is None and not outside_hidden(l, sc)]
        open_ = [l for l, _ in scored]
        leads = [x for x in scored if x[1]["photoWork"] or x[1]["reconfirm"]]
        concerns = [x for x in scored if x[1]["concern"]]
        deals = [x for x in scored if x[1]["isDeal"]]
        pend = [l for l in open_ if (l.get("check") or {}).get("status") == "pending"]
        stale = [l for l, sc in scored if refresh_due(l, sc, nums)[0]]
        sched = " · ".join(f"{who}: {schedule_line(sid, s, plan['info'].get(sid) or due_info(sid, s, st.runs(), who, schedule_cfg(r)))}" for who, plan in plans.items())
        print(f"\n[{sid}] {s.get('name')} · kind {kind_key(s)} · sources {','.join(s.get('sources') or [])}")
        print(f"  schedule: {sched}")
        lim = limits_text(s)
        if lim:
            print(f"  limits: {lim}")
        rows = fair_rows(s)
        if rows:
            print(f"  fair prices: list {s.get('priceList')} · {len(rows)} rows · search by: {' | '.join(fair_queries(rows))}"
                  "  (ds prices shows the rows; ds match \"<title>\" says which search and row a card lands in)")
        elif s.get("priceList"):
            print(f"  fair prices: list {s.get('priceList')} has NO ROWS in {FAIR}; nothing in this search can be priced")
        print(f"  {len(open_)} open · market {money(mk['value']) if mk['value'] else '-'} ({mk['basis']}) · "
              f"{len(deals)} deals · {len(leads)} deal-priced needing checks · {len(concerns)} with concerns (caution) · "
              f"{len(pend)} pending checks · {len(stale)} due for refresh · {len(pg)} probably gone (hidden) · "
              f"{len(outs)} outside the search's limits (hidden)")
    print("\nSITES (route state, last read)")
    for sid, s in sorted(st.sites().items()):
        rs = []
        for c in ("cloud", "pc"):
            x = s.get(c)
            if x:
                rs.append(f"{c}:{x.get('state')}@{str(x.get('at') or '')[:16]}")
        print(f"  {sid:14} how={s.get('how', '?'):5} " + "  ".join(rs))
    print("\nCOLLECTORS (last check-in, heartbeat.json; every run checks in, even with nothing due)")
    hb = st.heartbeat()
    for c in ("cloud", "pc"):
        b = hb.get(c)
        print(f"  {c:5} " + (f"{b.get('at')} {b.get('result')}: {str(b.get('note') or '')[:100]}" if isinstance(b, dict) else "no check-in yet"))
    print("\nLAST RUNS")
    seen = set()
    for run in st.runs():
        key = (run.get("collector"), run.get("searchId"))
        if key in seen:
            continue
        seen.add(key)
        print(f"  {run.get('at')} {str(run.get('collector')):5} {run.get('searchId')}: {str(run.get('note'))[:110]}")
    ops = pending_ops(st)
    if ops:
        print(f"\n{len(ops)} change(s) not yet committed")


def limits_text(s):
    """The search's kind limits in words, e.g. "models Blizzard Brahma 88; lengthCm 170-185; bindings yes"."""
    bits = []
    if s.get("models"):
        bits.append("models " + ", ".join(str(m) for m in s["models"]))
    if fair_rows(s):
        bits.append("models and prices from the fair-price table")
    for k, v in sorted((s.get("specLimits") or {}).items()):
        if isinstance(v, dict) and (v.get("min") is not None or v.get("max") is not None):
            bits.append(f"{k} {v.get('min') if v.get('min') is not None else 'any'}-{v.get('max') if v.get('max') is not None else 'any'}")
        elif isinstance(v, list) and v:
            bits.append(f"{k} {'/'.join(map(str, v))}")
    est = num(kind_of(s).get("shipEstimate"))
    if est:
        bits.append(f"ship-in with no shipping price +{money(est)}")
    if kind_of(s).get("nearFirst"):
        bits.append("pickup first")
    return "; ".join(bits)


def cmd_listings(st, argv):
    if not argv:
        die("listings <searchId> [--source S] [--open] [--pending] [--leads] [--stale] [--json]  (--open leaves out gone, passed, probably gone and outside the search's limits)")
    sid = argv[0]
    s = st.searches().get(sid) or die(f"no search {sid}")
    nums = st.rules().get("numbers", {})
    L = st.all_listings()
    mk = market_for(s, sid, L, nums)
    sites = st.sites()
    rows = []
    for l in L.values():
        if l.get("searchId") != sid:
            continue
        if "--source" in argv and l.get("source") != argv[argv.index("--source") + 1]:
            continue
        sc = score(l, s, mk, nums)
        sc["probablyGone"] = probably_gone(l, sc, sites, nums)
        open_ = not l.get("gone") and l.get("status") != "passed" and sc["probablyGone"] is None and not outside_hidden(l, sc)
        if "--open" in argv and not open_:
            continue
        if "--pending" in argv and (l.get("check") or {}).get("status") != "pending":
            continue
        if "--leads" in argv and not (sc["lead"] and open_):
            continue
        if "--stale" in argv and not (open_ and refresh_due(l, sc, nums)[0]):
            continue
        rows.append((l, sc))
    rows.sort(key=lambda x: (x[1]["pct"] is None, -(x[1]["pct"] or 0)))
    if "--json" in argv:
        print(json.dumps([dict(l, _score=sc) for l, sc in rows], indent=1, ensure_ascii=False))
    else:
        for l, sc in rows:
            print(line(l, sc))
        print(f"({len(rows)} listings)")


def refresh_due(l, sc, nums):
    """Hours after which an open listing is due for a price refresh: numbers.refreshHours, or
    numbers.refreshHoursSlow when it is priced more than numbers.slowOverPct% over its reference."""
    slow = sc["pct"] is not None and sc["pct"] < -nums.get("slowOverPct", 15) / 100
    limit = nums.get("refreshHoursSlow", 72) if slow else nums.get("refreshHours", 12)
    return hours_since(l.get("lastChecked") or l.get("lastSeen") or "") > limit, slow


def collector_sources(st, who):
    if not who:
        return None
    return {k for k, v in st.sites().items() if (v.get("how") or "cloud") == who}


# ---------------------------------------------------------------- v2.12: price rating, watched listings, offers email
def rating_cfg(rules):
    r = (rules or {}).get("rating") or {}
    g = lambda k, d: num(r.get(k)) if num(r.get(k)) is not None else d
    return {"closePts": g("closePts", 10), "fairPct": g("fairPct", 10), "highPct": g("highPct", 30)}


def is_bid(l):
    return l.get("priceKind") == "bid" or bool(re.search(r"\bauction\b", str(l.get("title") or ""), re.I))


def rate_of(l, s, sc, nums, rc):
    """The page's price rating (rateOf in index.html): deal, close, fair, high, over or none."""
    p = sc.get("pct")
    if p is None or is_bid(l) or sc.get("damaged"):  # v2.17: the fair prices are for a sound pair
        return "none"
    thr = (num(s.get("dealPct")) if num(s.get("dealPct")) is not None else nums.get("dealPctDefault", 15)) / 100
    if p >= thr:
        return "deal"
    if p >= thr - rc["closePts"] / 100:
        return "close"
    if p > -rc["fairPct"] / 100:
        return "fair"
    if p > -rc["highPct"] / 100:
        return "high"
    return "over"


def deal_at(l, s, sc, nums):
    """The asking price at or under which the listing crosses the deal line, its shipping and any likely remount
    counted (dealAt in index.html)."""
    price = num(l.get("price"))
    if not sc.get("ref") or price is None or is_bid(l) or sc.get("damaged"):
        return None
    thr = (num(s.get("dealPct")) if num(s.get("dealPct")) is not None else nums.get("dealPctDefault", 15)) / 100
    extra = (sc["cost"] - price) if sc.get("cost") is not None else 0  # shipping, plus a likely remount (v2.18)
    x = math.floor(sc["ref"] * (1 - thr) - extra)
    if num(s.get("maxPrice")) is not None:
        x = min(x, math.floor(num(s.get("maxPrice")) - extra + (sc.get("bootAdd") or 0)))
    return x if x > 0 else None


def price_at(l, when):
    """The listing's asking price at a past time: priceHistory holds each earlier price with when it was replaced."""
    t = parse_iso(when) if when else None
    if t is not None:
        for h in l.get("priceHistory") or []:
            at = parse_iso((h or {}).get("at"))
            if at is not None and at > t and num(h.get("price")) is not None:
                return num(h.get("price"))
    return num(l.get("price"))


def days_listed(l):
    t = parse_iso(l.get("postedAt") or l.get("foundAt"))
    return None if t is None else max(0, int((datetime.now(timezone.utc) - t).total_seconds() // 86400))


def watch_reasons(l, mark, sc, pg):
    """Why a watched listing goes in this run's email, or []. watchAlert (set by `ds watchsent`) is what the last
    email said; before any, the baseline is the price when Cameron started watching (status.json at)."""
    wa = l.get("watchAlert") or {}
    price, target = num(l.get("price")), num(mark.get("target"))
    out = []
    if l.get("gone") or pg is not None:
        if not wa.get("gone"):
            out.append("gone" if l.get("gone") else f"probably gone (unseen {pg} d)")
        return out
    base = num(wa.get("price")) if wa.get("price") is not None else price_at(l, mark.get("at"))
    if price is not None and base is not None and price < base:
        out.append(f"price drop {money(base)} -> {money(price)}")
    sent = num(wa.get("price"))
    if price is not None and target is not None and price <= target and not (sent is not None and sent <= target):
        out.append(f"at or under your {money(target)} target")
    return out


def offers_due(st, sid, now=None):
    """(due, why) for the weekly worth-an-offer email of one search: Sunday (Denver time), or any day once a Sunday
    was missed, and never twice in 6 days. Run records with offersEmailed: true mark the sends."""
    cfg = schedule_cfg(st.rules())
    now = now or datetime.now(timezone.utc)
    last = None
    for r in st.runs():
        if r.get("searchId") == sid and r.get("offersEmailed") is True:
            t = parse_iso(r.get("at"))
            if t is not None and (last is None or t > last):
                last = t
    if last is not None and (now - last).total_seconds() < 6 * 86400:
        return False, f"sent {to_local(last, cfg['tz']).strftime('%a %b %d')}"
    sunday = to_local(now, cfg["tz"]).weekday() == 6
    if sunday:
        return True, "Sunday"
    if last is not None and (now - last).total_seconds() >= 8 * 86400:
        return True, "a Sunday was missed"
    return False, "waits for Sunday"


def cmd_queue(st, argv):
    """queue <searchId> refresh|photos|years|watched|offers [--for cloud|pc] [--all] [--json]
    refresh: open listings due for a price refresh, in the rules' order, capped at numbers.maxRefreshPerRun.
    photos:  deal-priced listings that need the PC's photo check or a price re-confirm, best deal first.
    years:   (v2.19) open listings of a table search with a photo and no model year from the ad or the photos, nearest
             first, capped at numbers.maxYearLooksPerRun. One with yearLook (the photos were looked at and didn't settle
             it) stays out.
    watched: (v2.12) listings Cameron watches whose price dropped, reached his target or went away since the last email.
    offers:  (v2.12) Close-rated listings near you for the weekly worth-an-offer email, and whether that email is due."""
    if len(argv) < 2 or argv[1] not in ("refresh", "photos", "years", "watched", "offers"):
        die("queue <searchId> refresh|photos|years|watched|offers [--for cloud|pc] [--all] [--json]")
    if argv[1] in ("watched", "offers"):
        return cmd_queue_mail(st, argv)
    sid, kind = argv[0], argv[1]
    s = st.searches().get(sid) or die(f"no search {sid}")
    # v2.7: a collector gets no work for a search that is off or not due this run.
    nd = not_due_here(st, sid)
    if nd:
        print("[]" if "--json" in argv else f"(0: {sid} is {nd}; skip it this run)")
        return
    nums = st.rules().get("numbers", {})
    L = st.all_listings()
    mk = market_for(s, sid, L, nums)
    who = argv[argv.index("--for") + 1] if "--for" in argv else None
    srcs = collector_sources(st, who) if kind == "refresh" else None
    sites = st.sites()
    rows = []
    for l in L.values():
        if l.get("searchId") != sid or l.get("gone") or l.get("status") == "passed":
            continue
        if srcs is not None and l.get("source") not in srcs:
            continue
        sc = score(l, s, mk, nums)
        if kind == "years":
            if (model_years(l) or l.get("yearLook") or outside_hidden(l, sc) or probably_gone(l, sc, sites, nums) is not None
                    or not (l.get("photoUrls") or l.get("cardPhoto")) or not graphics_for(st, l, s)):
                continue
            rows.append((l, sc, (sc["homeDist"] if sc["homeDist"] is not None else 1e9, l.get("foundAt") or ""),
                         f"estimate the model year from the photos with `ds graphics {l['id']}`"))
        elif kind == "photos":
            if not (sc["photoWork"] or sc["reconfirm"]):
                continue
            why = "re-confirm price" if sc["reconfirm"] else (
                "check passed" if sc["checkPassed"] else f"L{sc['needLevel']} check" + ("" if l.get("verified") is not False else ", ad not opened yet"))
            if sc["holds"]:
                # v2.13: a held lead (table search) needs what it is missing settled from the ad, its photos or the seller.
                why += f"; settle {', '.join(HOLD_TEXT.get(h, h) for h in sc['holds'])} from the ad and photos (no alert until then)"
            if (sc["bootFit"] or {}).get("status") == "unknown":
                why += "; for the boot check, read the binding's name, its sole-length mark and the brake width if a photo shows them"
            if sc["yearLead"]:
                why += ", settle the model year from the topsheet (a deal only if it is the newer version)"
            if not sc["reconfirm"] and graphics_for(st, l, s):
                why += f"; compare the topsheets with `ds graphics {l['id']}`"
            # v2.6: for a kind with nearFirst (skis), listings within radiusMi come before ship-in ones.
            far = 1 if (sc["nearFirst"] and not sc["inRadius"]) else 0
            rows.append((l, sc, (0 if sc["reconfirm"] else 1, far, -(sc["pct"] or 0), sc["homeDist"] if sc["homeDist"] is not None else 1e9), why))
        else:
            # Order (v2.1): deal-priced leads, then listings Cameron marked, then everything else that is due,
            # oldest first. Unverified listings count as due but no longer jump the queue: shop cards the
            # reader can't open were filling every slot.
            # v2.5: a listing outside the search's limits isn't refreshed unless Cameron marked it.
            if outside_hidden(l, sc):
                continue
            due, slow = refresh_due(l, sc, nums)
            unv = l.get("verified") is False
            if not (due or sc["lead"] or unv):
                continue
            pg = probably_gone(l, sc, sites, nums)
            # v2.4: probably-gone listings come last; re-opening one that is still live brings it back.
            tier = 0 if sc["lead"] else 1 if l.get("status") in ("watching", "contacted") else 3 if pg is not None else 2
            if tier == 1 and not due:
                continue
            last = l.get("lastChecked") or l.get("lastSeen") or ""
            why = ["deal-priced", "you marked it", "unverified" if unv else ("slow tier" if slow else "due"), f"probably gone, unseen {pg} d"][tier]
            rows.append((l, sc, (tier, last), why))
    rows.sort(key=lambda x: x[2])
    total = len(rows)
    if kind in ("refresh", "years") and "--all" not in argv:
        rows = rows[: int(nums.get("maxRefreshPerRun", 25) if kind == "refresh" else nums.get("maxYearLooksPerRun", 12))]
    if "--json" in argv:
        print(json.dumps([dict(l, _score=sc, _why=why) for l, sc, _, why in rows], indent=1, ensure_ascii=False))
        return
    for l, sc, _, why in rows:
        print(line(l, sc) + f" | {why}")
    print(f"({len(rows)} of {total} {dict(refresh='due for refresh', years='with no model year yet').get(kind, 'needing photo checks or a price re-confirm')})")


def cmd_queue_mail(st, argv):
    sid, kind = argv[0], argv[1]
    s = st.searches().get(sid) or die(f"no search {sid}")
    nd = not_due_here(st, sid)
    if nd:
        print("[]" if "--json" in argv else f"(0: {sid} is {nd}; skip it this run)")
        return
    rules = st.rules()
    nums, rc = rules.get("numbers", {}), rating_cfg(rules)
    L = st.all_listings()
    marks = st.status()
    mk = market_for(s, sid, L, nums)
    sites = st.sites()
    rows = []
    head = ""
    if kind == "watched" and s.get("alerts") == "off":
        print("[]" if "--json" in argv else f"(0: {sid} has email alerts off)")
        return
    if kind == "offers":
        if s.get("offerEmail") is not True:
            print("[]" if "--json" in argv else f"(0: {sid} has the weekly worth-an-offer email off)")
            return
        due, why = offers_due(st, sid)
        head = f"WEEKLY OFFERS EMAIL for {sid}: {'DUE this run (' + why + ')' if due else 'not due (' + why + ')'}"
        if not due and "--all" not in argv:
            print("[]" if "--json" in argv else f"(0: {head})")
            return
    for l in L.values():
        if l.get("searchId") != sid or l.get("status") == "passed":
            continue
        sc = score(l, s, mk, nums)
        pg = probably_gone(l, sc, sites, nums)
        if kind == "watched":
            if l.get("status") != "watching":
                continue
            why = watch_reasons(l, marks.get(l["id"]) or {}, sc, pg)
            if not why:
                continue
            if sc["damaged"]:
                why.append("rated DAMAGED (" + damage_text(cond_of(l, s)["damage"], cond_cfg(s)) + "): say so in the email")
            rows.append((l, sc, (0 if any("target" in w for w in why) else 1, -(sc["pct"] or -9)), "; ".join(why)))
        else:
            if l.get("gone") or pg is not None or outside_hidden(l, sc) or not sc["inRadius"]:
                continue
            if rate_of(l, s, sc, nums, rc) != "close" or sc["damaged"]:  # v2.17: a pair rated damaged isn't worth an offer
                continue
            at, d = deal_at(l, s, sc, nums), days_listed(l)
            why = (f"close: a deal at {money(at)}" if at else "close") + (f", listed {d} d" if d is not None else "") + \
                  ("" if l.get("verified") is not False else ", ad not opened yet: open it first")
            rows.append((l, sc, (-(sc["pct"] or 0), sc["homeDist"] if sc["homeDist"] is not None else 1e9), why))
    rows.sort(key=lambda x: x[2])
    if "--json" in argv:
        print(json.dumps([dict(l, _score=sc, _why=why, _dealAt=deal_at(l, s, sc, nums), _daysListed=days_listed(l),
                               _boot=boot_line(sc["bootFit"])) for l, sc, _, why in rows], indent=1, ensure_ascii=False))
        return
    if head:
        print(head)
    for l, sc, _, why in rows:
        print(line(l, sc) + f" | {why}")
        if sc["bootFit"]:
            print("    BOOT: " + boot_line(sc["bootFit"]))
    print(f"({len(rows)} {'watched listing(s) with news for Cameron' if kind == 'watched' else 'Close listing(s) near you'})")


def op_watchsent(st, ids, at):
    out = []
    for lid in ids:
        rel, m = st.find(lid)
        if m is None:
            out.append(f"{lid}: no such listing, skipped")
            continue
        l = m[lid]
        l["watchAlert"] = {"price": num(l.get("price")), "at": at, "gone": bool(l.get("gone"))}
        st.write(rel, m)
        out.append(f"{lid}: watchAlert {money(l.get('price'))}")
    return "; ".join(out)


def cmd_due(st, argv):
    """due [--for cloud|pc] [--json]: this run's plan. For a collector it is worked out once, at the run's start."""
    who = argv[argv.index("--for") + 1] if "--for" in argv else COLLECTOR or None
    if who not in (None, "cloud", "pc"):
        die("due [--for cloud|pc] [--json]")
    whos = [who] if who else ["cloud", "pc"]
    plans = {w: run_plan(st, w) for w in whos}
    if "--json" in argv:
        print(json.dumps(plans[whos[0]] if len(whos) == 1 else plans, indent=1))
        return
    ss = st.searches()
    for w, plan in plans.items():
        print(f"{w} run, planned {plan['at']}:")
        for sid, s in ss.items():
            i = plan["info"].get(sid) or {}
            print(f"  {sid:22} {schedule_line(sid, s, i) if i else '?'}" + (f" · last {w} run {str(i.get('last'))[:16]}" if i.get("last") else ""))
        print(f"DUE THIS RUN ({w}): " + (" ".join(plan["due"]) if plan["due"] else "nothing. Read pasted links only, write no run records, then check in (ds beat nothing-due) and commit."))


def not_due_here(st, sid):
    """For a collector: why a search gets no work this run (off or not due), or None when it is due."""
    if not COLLECTOR:
        return None
    plan = run_plan(st)
    if sid in plan["due"]:
        return None
    why = (plan["info"].get(sid) or {}).get("why") or "not due"
    return "off" if why == "off" else "not due this run: " + why


def row_line(l, s, nums):
    """v2.13: the row a table-search listing matched and why, for the deal email: "Matched Line Blade, Current shape,
    older 2021-2023 · 181 cm · model year 2022 · fair $325 · deal at $260 · list 2026-12-17 r2". None when it
    fits no row. Read from the table as loaded now, never from the stamp."""
    m = fair_match(l, s)
    if not m or m.get("row") in (None, "none"):
        return None
    raw = next((r["raw"] for r in FAIR_ROWS if r["id"] == m["row"]), {})
    thr = (num(s.get("dealPct")) if num(s.get("dealPct")) is not None else nums.get("dealPctDefault", 15)) / 100
    L, Y = num((l.get("specs") or {}).get("lengthCm")), model_years(l)
    bits = [f"Matched {raw.get('ski') or raw.get('model')}, {raw.get('version') or 'row'} {raw.get('model_years') or ''}".strip(),
            ("length not known" if L is None else f"{int(L)} cm stated, likely {m['nearLength']} (not confirmed)"
             if m.get("nearLength") is not None else f"{int(L)} cm"),
            f"model year {years_text(Y)}",
            f"fair {money(m['price'])}", f"deal at {money(m['price'] * (1 - thr))}",
            f"list {FAIR_VERSION or '(no version)'}"]
    return " · ".join(bits)


def cmd_score(st, sid):
    s = st.searches().get(sid) or die(f"no search {sid}")
    nd = not_due_here(st, sid)
    if nd:
        print(f"(0: {sid} is {nd}; no checks or deal emails for it this run)")
        return
    nums = st.rules().get("numbers", {})
    L = st.all_listings()
    mk = market_for(s, sid, L, nums)
    print(f"{s.get('name')}: market {money(mk['value']) if mk['value'] else '-'} ({mk['basis']}); deal = "
          f"{num(s.get('dealPct')) or nums.get('dealPctDefault')}% under, ceiling {money(s.get('maxPrice'))}, near-you {s.get('radiusMi')} mi of {s.get('zip')}"
          + (f"; fair-price list {FAIR_VERSION or '(no version)'}" if fair_rows(s) else ""))
    n = outs = ready = waiting = 0
    for l in L.values():
        if l.get("searchId") != sid or l.get("gone") or l.get("status") == "passed":
            continue
        sc = score(l, s, mk, nums)
        if outside_hidden(l, sc):
            outs += 1
            continue
        if sc["underMarket"] or sc["isDeal"] or sc["yearLead"]:
            n += 1
            ready += 1 if sc["ready"] else 0
            waiting += 1 if (sc["isDeal"] and not sc["ready"]) else 0
            print(line(l, sc) + f" | ref {money(sc['ref'])} cost {money(sc['cost'])}"
                  f"{' | branded' if sc['branded'] else ''}{'' if sc['fresh'] else ' | price not confirmed in ' + str(nums.get('priceFreshHours')) + ' h'}")
            rl = row_line(l, s, nums) if fair_rows(s) else None
            if rl:
                print("    ROW: " + rl)
            pl = condition_line(l, s)  # v2.17: goes into the deal email word for word, like ROW
            if pl:
                print("    PHOTOS: " + pl)
            if sc["bootFit"]:  # v2.18: the same, under PHOTOS
                print("    BOOT: " + boot_line(sc["bootFit"]))
    print(f"({n} deal-priced, {ready} ready to email; {outs} outside the search's limits left out, never deals)")
    if waiting:
        print("Email only listings marked READY TO EMAIL. A DEAL that isn't ready needs its ad re-opened and upserted with its live sign; then run ds score again.")


def alert_refusal(st, lid):
    """v2.13: why `ds alerted <id>` must refuse, or None. A deal email goes out only for a listing that is a deal
    right now against the loaded table and whose ad was opened with a live sign in the last alertOpenHours."""
    L = st.all_listings()
    l = L.get(lid)
    if not l:
        return f"no listing {lid}"
    s = st.searches().get(l.get("searchId")) or {}
    if (s.get("alerts") or "deals") != "deals":
        return None  # digest emails list what was found, not deals
    nums = st.rules().get("numbers", {})
    sc = score(l, s, market_for(s, l.get("searchId"), L, nums), nums)
    if sc["ready"]:
        return None
    why = []
    if sc["staleBoot"]:
        why.append("its boot & binding check is out of date (run ds boot)")
    elif sc["stale"]:
        why.append("its fair-price stamp is from an older list (run ds prices stamp)")
    if sc["outside"]:
        why.append("it is outside the search (" + ", ".join(sc["outside"]) + ")")
    if sc["holds"]:
        why.append("it still needs " + ", ".join(HOLD_TEXT.get(h, h) for h in sc["holds"]))
    if sc["damaged"]:
        why.append("its photos show serious damage (" + damage_text(cond_of(l, s)["damage"], cond_cfg(s)) + ")")
    if not sc["isDeal"] and not why:
        why.append("ds score doesn't call it a DEAL" + ("" if sc["checkPassed"] else " (check not passed at the level its price needs)")
                   + ("" if sc["fresh"] else " (price not confirmed recently)"))
    if sc["isDeal"] and not sc["openedRecently"]:
        why.append(f"its ad wasn't opened with a live sign in the last {nums.get('alertOpenHours', 2)} h")
    return "; ".join(why)


# ---------------------------------------------------------------- fair-price table commands (v2.9)
CSV_NEED = ("list_version", "list", "ski", "brand", "model", "search_keywords", "model_years", "match_lengths_cm", "fair_used_with_bindings_usd")
CSV_NUMBERS = ("rank", "tip_mm", "waist_mm", "tail_mm", "radius_m", "new_price_usd", "fair_used_with_bindings_usd",
               "score_exact_model", "score_whole_line", "my_length_cm")
CSV_DROP = ("deal_price_20pct_usd", "list_version")  # the deal price is the search's dealPct applied to the fair price;
# the list version (v2.13) is kept once for the whole table as listVersion, not on every row


def _slug(x):
    return re.sub(r"[^a-z0-9]+", "-", fold(x)).strip("-")


def load_csv_table(path):
    """Cameron's CSV -> (table, warnings). Every problem is listed and nothing is written when there is one."""
    import csv
    if not os.path.isfile(path):
        die(f"prices import: no file {path}")
    with open(path, newline="", encoding="utf-8-sig") as f:
        rd = csv.DictReader(f)
        cols = [(c or "").strip() for c in (rd.fieldnames or [])]
        raw = [{(k or "").strip(): (v or "").strip() for k, v in r.items() if k} for r in rd]
    missing = [c for c in CSV_NEED if c not in cols]
    if missing:
        die("prices import: the CSV has no column " + ", ".join(missing) + ". Nothing was changed.")
    rows, problems, warns, seen = [], [], [], set()
    for i, r in enumerate(raw, start=2):
        if not any(r.values()):
            continue
        where = f"line {i} ({r.get('ski') or r.get('model') or '?'} {r.get('model_years') or ''})".replace(" )", ")")
        row = {}
        for k in cols:
            v = r.get(k, "")
            if v == "" or k in CSV_DROP or not k:
                continue
            row[k] = (int(v) if re.fullmatch(r"-?\d+", v) else float(v)) if (k in CSV_NUMBERS and re.fullmatch(r"-?\d+(\.\d+)?", v)) else v
        for c in ("list", "model", "search_keywords"):
            if not r.get(c):
                problems.append(f"{where}: {c} is empty")
        fair = num(row.get("fair_used_with_bindings_usd"))
        if fair is None or fair <= 0:
            problems.append(f"{where}: fair_used_with_bindings_usd is not a price ({r.get('fair_used_with_bindings_usd')!r})")
        if not _ints(r.get("model_years"), 1990, 2100):
            problems.append(f"{where}: model_years has no year ({r.get('model_years')!r})")
        want = _ints(r.get("match_lengths_cm"), 80, 230)
        if not want:
            problems.append(f"{where}: match_lengths_cm has no length ({r.get('match_lengths_cm')!r})")
        made = _ints(r.get("lengths_made_cm"), 80, 230)
        if made and want and not set(want) <= set(made):
            warns.append(f"{where}: match length {sorted(set(want) - set(made))} is not in lengths_made_cm")
        deal = num(r.get("deal_price_20pct_usd"))
        if deal is not None and fair and abs(deal - fair * 0.8) > 0.5:
            warns.append(f"{where}: the CSV's deal price {money(deal)} is not 80% of fair {money(fair)}; the deal price comes from the search's dealPct")
        rid = _slug(f"{r.get('list')} {r.get('model')} {r.get('model_years')}")
        if rid in seen:
            problems.append(f"{where}: a second row for the same list, model and model_years")
        seen.add(rid)
        row["id"] = rid
        rows.append(row)
    if not rows:
        problems.append("the CSV has no rows")
    # v2.13: every row carries the list's version (list_version), one version for the whole file.
    vers = sorted({r.get("list_version", "") for r in raw if any(r.values())})
    if vers == [""] or "" in vers:
        problems.append("list_version is empty on " + ("every row" if vers == [""] else "some rows") + ": every row needs the list's version, e.g. 2026-12-17 r2")
    elif len(vers) > 1:
        problems.append("the rows carry more than one list_version (" + ", ".join(vers) + "): a list has one version")
    if problems:
        die("prices import: the CSV was refused and nothing was changed:\n  " + "\n  ".join(problems))
    table = {"note": "Cameron's fair used prices, bindings included: one row per model and model-year group. Imported from his CSV "
                     "by a build chat with ds.py prices import; collectors and the page only read it. Row fields keep the CSV's column names; "
                     "listVersion is the CSV's list_version (v2.13).",
             "listVersion": vers[0], "source": os.path.basename(path), "rows": rows}
    return table, warns


def table_check(st):
    """v2.13 (rules v1.16): the check every run starts with. Returns (headline, warnings) for the table searches:
    the loaded list's version; a search whose priceList has no rows or whose keywords label differs from the list;
    rows no search uses; listings whose fair-price stamp is from an older list; and a cloud fallback rotation left
    on a keyword that is no longer on the list. (None, []) when no search is a table search."""
    ss = st.searches()
    tables = {sid: x for sid, x in ss.items() if x.get("priceList")}
    if not tables:
        return None, []
    head = f"fair-price list {FAIR_VERSION or '(no version)'} · {len(FAIR_ROWS)} rows"
    warns = []
    if FAIR_ROWS and not FAIR_VERSION:
        warns.append(f"{FAIR} has no listVersion, so an old list can't be told from a new one: a build chat re-imports Cameron's CSV")
    used = set()
    for sid, x in tables.items():
        rows = fair_rows(x)
        if not rows:
            warns.append(f"{sid}: its priceList {x.get('priceList')!r} has no rows in {FAIR}; nothing in it can be priced")
            continue
        used.add(rows[0]["list"])
        want = ", ".join(fair_queries(rows))
        if str(x.get("keywords") or "") != want:
            warns.append(f"{sid}: its keywords label ({x.get('keywords')!r}) is not the list's ({want!r}); search by the list "
                         "(ds prices) and tell the build chat")
    loose = sorted({r["list"] for r in FAIR_ROWS} - used)
    if loose:
        warns.append("rows no search points at: list " + ", ".join(loose))
    L = st.all_listings()
    stale = [lid for lid, l in L.items() if not l.get("gone") and l.get("searchId") in tables and fair_rows(tables[l["searchId"]])
             and stamp_stale(l, fair_match(l, tables[l["searchId"]]))]
    if stale:
        warns.append(f"{len(stale)} listing(s) carry a fair-price stamp from an older list ({', '.join(stale[:4])}{' ...' if len(stale) > 4 else ''}): "
                     "run `ds prices stamp` now, before any scoring or email")
    old = [lid for lid, l in L.items() if not l.get("gone") and kind_key(ss.get(l.get("searchId"))) == "skis"
           and boot_stale(l, boot_fit(l, ss[l["searchId"]]))]
    if old:
        warns.append(f"{len(old)} listing(s) carry a boot & binding check that is out of date ({', '.join(old[:4])}{' ...' if len(old) > 4 else ''}): "
                     "run `ds boot` now, before any scoring or email")
    kws = {q for x in tables.values() for q in fair_queries(fair_rows(x))}
    for run in sorted(st.runs(), key=lambda r: str(r.get("at") or ""), reverse=True):  # newest first
        if run.get("collector") == "cloud" and run.get("searchId") in tables:
            mm = re.search(r"next run starts at ([a-z0-9][a-z0-9 '\-]*?)\s*(?:[),.;]|$)", str(run.get("note") or ""), re.I)
            if mm and mm.group(1).strip().lower() not in kws:
                warns.append(f'the cloud fallback rotation stopped at "{mm.group(1).strip()}", which is not on the list now: '
                             "start this run at the first keyword of `ds prices`")
            break
    return head, warns


def print_table_check(st):
    head, warns = table_check(st)
    if head is None:
        return
    print(f"TABLE CHECK: {head}" + (": ok" if not warns else f": {len(warns)} WARNING(S), copy each into the run note"))
    for w in warns:
        print("  WARNING: " + w)


def import_preview(st, table):
    """v2.13: what loading `table` would change, before anything is written: the list version, models added,
    removed and re-ranked per list, and what happens to every stored listing of a table search."""
    old_v, new_v = FAIR_VERSION, table.get("listVersion")
    print(f"  list version: {old_v or '(none loaded)'} -> {new_v}")
    old_rows, new_rows = list(FAIR_ROWS), [parse_fair_row(r) for r in table["rows"]]

    def order(rows, pl):
        out = []
        for r in rows:
            name = str(r["raw"].get("ski") or r["raw"].get("model") or "")
            if r["list"] == pl and name not in out:
                out.append(name)
        return out

    def prices(rows, pl):
        return [(str(r["raw"].get("ski") or r["raw"].get("model") or ""), r["years"], r["fair"]) for r in rows if r["list"] == pl]
    # v2.14: a list that leaves while another arrives with the same models in the same order is a rename
    # (list r3: playful -> surf_freestyle), not a removal plus an addition.
    old_lists, new_lists = {r["list"] for r in old_rows}, {r["list"] for r in new_rows}
    renamed = {}
    for o in sorted(old_lists - new_lists):
        for n in sorted(new_lists - old_lists - set(renamed.values())):
            if order(old_rows, o) and order(old_rows, o) == order(new_rows, n):
                renamed[o] = n
                break
    for pl in sorted(old_lists | new_lists):
        if pl in renamed.values():
            continue
        if pl in renamed:
            n = renamed[pl]
            same = prices(old_rows, pl) == prices(new_rows, n)
            print(f"  list {pl}: renamed {n}: " + " > ".join(order(new_rows, n)) + ("  (same models, same order, same prices)" if same else "  (same models and order; prices or years differ, see below)"))
            continue
        a, b = order(old_rows, pl), order(new_rows, pl)
        add, gone = [x for x in b if x not in a], [x for x in a if x not in b]
        moved = a != b and not add and not gone
        print(f"  list {pl}: " + (" > ".join(b) or "(no rows)") + ("" if a != b else "  (same models, same order)"))
        if add:
            print(f"      added: {', '.join(add)}")
        if gone:
            print(f"      removed: {', '.join(gone)}")
        if (add or gone or moved) and a:
            print(f"      was: {' > '.join(a)}")
    marks = st.status()
    ss = st.searches()
    cats = {}
    set_fair(table)
    try:
        for lid, l in st.all_listings().items():
            s = ss.get(l.get("searchId")) or {}
            if l.get("gone") or not s.get("priceList"):
                continue
            new = stamp_of(fair_match(l, s))
            o_row, n_row = l.get("refRow"), new.get("refRow")
            if (o_row, num(l.get("refPrice")), num(l.get("refAlt"))) == (n_row, num(new.get("refPrice")), num(new.get("refAlt"))):
                continue
            if n_row == "none" and o_row not in (None, "none"):
                cat = "leave the list (Outside search, kept)"
            elif o_row == "none" and n_row not in (None, "none"):
                cat = "come back onto the list"
            elif o_row and n_row and any(o_row.startswith(_slug(o) + "-") and n_row == _slug(n) + o_row[len(_slug(o)):] for o, n in renamed.items()):
                cat = "keep their row under the list's new name"
            elif o_row != n_row:
                cat = "move to another row"
            else:
                cat = "keep their row at a new price"
            flags = [f for f, on in (("emailed", l.get("alertedAt")), (str((marks.get(lid) or {}).get("status")), (marks.get(lid) or {}).get("status") in ("watching", "contacted"))) if on]
            cats.setdefault(cat, []).append(f"{lid} {money(l.get('price'))} {str(l.get('title') or '')[:50]}: {o_row} -> {n_row}"
                                            + (f" [{', '.join(flags)}]" if flags else ""))
        labels = []
        for sid, x in ss.items():
            rows = fair_rows(x)
            if x.get("priceList") and rows and x.get("keywords") != ", ".join(fair_queries(rows)):
                labels.append(f"{sid}: {x.get('keywords')!r} -> {', '.join(fair_queries(rows))!r}")
        new_kws = {q for x in ss.values() for q in fair_queries(fair_rows(x))}
    finally:
        set_fair(st.fair())
    old_kws = {q for x in ss.values() for q in fair_queries(fair_rows(x))}
    if not cats:
        print("  stored listings: no change")
    for cat, items in cats.items():
        print(f"  stored listings that {cat}: {len(items)}")
        for it in items[:8]:
            print(f"      {it}")
        if len(items) > 8:
            print(f"      ... and {len(items) - 8} more")
    for x in labels:
        print(f"  search label (rewritten on import): {x}")
    for sid, x in ss.items():
        if not x.get("priceList"):
            continue
        for fld in ("notes", "verifyNotes"):
            hits = sorted(k for k in old_kws - new_kws if phrase_at(k, _flat(_toks(x.get(fld)))))
            if hits:
                print(f"  note: {sid} {fld} name {', '.join(hits)}, which leave the list: a build chat rewrites them")
    return old_v, new_v, renamed


def cmd_prices(st, argv):
    if argv and argv[0] == "stamp":
        record(st, "prices", {"table": None})
        return
    if argv and argv[0] == "import":
        if COLLECTOR:
            die("prices import: only a build chat changes the fair-price table")
        if len(argv) < 2:
            die("prices import <csv> [--dry]")
        table, warns = load_csv_table(argv[1])
        old_v, new_v, renamed = import_preview(st, table)
        if old_v and new_v and new_v < old_v and "--allow-older" not in argv:
            die(f"prices import: list {new_v} is older than the loaded {old_v}; nothing was changed. Pass --allow-older to load it on purpose.")
        if old_v and new_v == old_v and [r for r in table["rows"]] != [r for r in (st.fair().get("rows") or [])]:
            warns.append(f"the CSV has the loaded version ({new_v}) but different rows: ask Cameron for a new list_version")
        old = {r.get("id"): r for r in (st.fair().get("rows") or []) if isinstance(r, dict)}
        new = {r["id"]: r for r in table["rows"]}
        f = "fair_used_with_bindings_usd"
        # v2.14: a row of a renamed list (same model and years under the list's new key) is the same row renamed.
        was = {}
        for o, n in renamed.items():
            for rid in new:
                if rid.startswith(_slug(n) + "-") and (_slug(o) + rid[len(_slug(n)):]) in old:
                    was[rid] = _slug(o) + rid[len(_slug(n)):]
        for rid, r in new.items():
            if rid in was:
                o_r = {k: v for k, v in old[was[rid]].items() if k not in ("id", "list")}
                diff = sorted(k for k in set(o_r) | set(r) if k not in ("id", "list") and o_r.get(k) != r.get(k))
                print(f"  renamed  {was[rid]} -> {rid}: fair {money(r.get(f))}" + (f" (also changed: {', '.join(diff)})" if diff else ""))
            elif rid not in old:
                print(f"  new      {rid}: fair {money(r.get(f))}")
            elif num(old[rid].get(f)) != num(r.get(f)):
                print(f"  price    {rid}: fair {money(old[rid].get(f))} -> {money(r.get(f))}")
            elif old[rid] != r:
                print(f"  changed  {rid}: " + ", ".join(sorted(k for k in set(old[rid]) | set(r) if old[rid].get(k) != r.get(k))))
        for rid in old:
            if rid not in new and rid not in was.values():
                print(f"  removed  {rid}")
        if {k: v for k, v in st.fair().items() if k != "source"} == {k: v for k, v in table.items() if k != "source"}:
            print("  no change: the table already matches this CSV")
        lists = {str(r.get("list") or "").strip().lower() for r in table["rows"]}
        used = {str(x.get("priceList") or "").strip().lower() for x in st.searches().values() if x.get("priceList")}
        for x in sorted(lists - used):
            warns.append(f"list {x!r} has rows but no search points at it (a search's priceList)")
        for x in sorted(used - lists):
            warns.append(f"a search's priceList is {x!r} but the CSV has no rows for it")
        for x in sorted({str(r.get("ski") or "") for r in table["rows"]}):  # v2.17
            if not guide_for(st, x):
                warns.append(f"{x} is not in the year guide ({GRAPHICS}): a build chat adds which graphic goes with which year")
        for w in warns:
            print("  note: " + w)
        if "--dry" in argv:
            print(f"dry run: {len(table['rows'])} rows read, nothing written")
            return
        record(st, "prices", {"table": table})
        return
    t = st.fair()
    print(f"{FAIR} · list {FAIR_VERSION or '(no version)'} · {len(FAIR_ROWS)} rows" + (f" · from {t.get('source')}" if t.get("source") else ""))
    print_table_check(st)
    nums = st.rules().get("numbers", {})
    shown = set()
    for sid, s in st.searches().items():
        rows = fair_rows(s)
        if not rows:
            continue
        thr = (num(s.get("dealPct")) if num(s.get("dealPct")) is not None else nums.get("dealPctDefault", 15)) / 100
        print(f"\n[{sid}] {s.get('name')} · list {s.get('priceList')} · a deal is {thr * 100:.0f}% or more under fair, shipping counted")
        last_note = {}
        for r in rows:
            raw = r["raw"]
            shown.add(r["id"])
            print(f"  {r['id']}: {raw.get('ski')} | {raw.get('version')} | {raw.get('model_years')} | {', '.join(map(str, sorted(r['lengths'])))} cm | "
                  f"fair {money(r['fair'])} | deal at {money(r['fair'] * (1 - thr))} or less")
            print(f"      keywords: {'; '.join(r['kw'])}" + (f"   not: {'; '.join(r['ex'])}" if r["ex"] else ""))
            # v2.13: the row's own notes are the model check (what tells this version and its siblings apart);
            # the search's verifyNotes no longer name models.
            note = str(raw.get("notes") or "").strip()
            name = str(raw.get("ski") or raw.get("model") or "")
            if note and last_note.get(name) != note:
                print(f"      model check: {note}")
                last_note[name] = note
        print(f"  search by: {' | '.join(fair_queries(rows))}")
    loose = [r["id"] for r in FAIR_ROWS if r["id"] not in shown]
    if loose:
        print("\nrows no search points at: " + ", ".join(loose))
    # One combined read per site for the table searches (this run's due ones for a collector, else every one that is on).
    ss = st.searches()
    due = set(run_plan(st)["due"]) if COLLECTOR else {sid for sid, x in ss.items() if search_on(x)}
    rows = [r for sid, x in ss.items() if sid in due for r in fair_rows(x)]
    q = fair_queries(rows)
    if q:
        who = "due this run" if COLLECTOR else "that are on"
        print(f"\nCOMBINED QUERIES for the table searches {who} ({', '.join(sid for sid, x in ss.items() if sid in due and fair_rows(x))}): read each shared site once, then file every card with ds match")
        # A keyword of several words is quoted, so "bent 100" is that phrase and not any ad with both words in it.
        qq = [f'"{k}"' if " " in k else k for k in q]
        # v2.13: the combined query makes a URL too long for the cloud reader, and <area>.craigslist.org/search/sss
        # drops the query on its redirect. v2.15.1: searches with few words share a query (craigslist_groups).
        print("  Craigslist, each OR query below once per area (searches whose words fit share one), at https://www.craigslist.org/search/area/<area>?cat=sss&query=<the query url-encoded>:")
        for sids, sq in craigslist_groups(ss, due):
            print(f"    {' + '.join(sids)}: (" + "|".join(sq) + ")")
        print("  eBay, one OR query: (" + ",".join(qq) + ")")
        print("  one at a time elsewhere: " + " · ".join(q))


def cmd_boot(st, argv):
    """boot: print the boot record and the binding table, check every ski listing again, and count the results."""
    if not BOOT:
        die("boot: rules.json has no bootCheck with a boot sole length, so there is nothing to check against")
    b = BOOT["boot"]
    print(f"Boot: {b.get('name') or 'boot'} · {_mm(num(b['bslMm']))} mm sole · {b.get('sole')} · a likely remount adds {money(BOOT.get('remountCost'))} · "
          f"heel remount up to {_mm(num(BOOT.get('maxGapMm')) or 30)} mm off, remount past that")
    for r in BOOT.get("bindings") or []:
        g = {"yes": "takes GripWalk", "no": "no GripWalk", "check": r.get("gripWalkNote") or "GripWalk: check"}.get(
            r.get("gripWalk"), "takes GripWalk when the name says so" + (f" (and {', '.join(r['gripWalkNames'])})" if r.get("gripWalkNames") else ""))
        move = f"fits {r['fitsMm'][0]}-{r['fitsMm'][1]} mm" if r.get("demo") else f"heel moves {_mm(num(r.get('moveMm')))} mm in all"
        print(f"  {r.get('id')}: {r.get('name')} | {move} | {g} | source: {r.get('source')}")
    record(st, "boot", {})
    ss, L, nums = st.searches(), st.all_listings(), st.rules().get("numbers", {})
    for sid, s in ss.items():
        if kind_key(s) != "skis":
            continue
        mk, n = market_for(s, sid, L, nums), {}
        for l in L.values():
            if l.get("searchId") == sid and l.get("bootFit") and not l.get("gone") and l.get("status") != "passed" and not outside_hidden(l, score(l, s, mk, nums)):
                n[l["bootFit"]["status"]] = n.get(l["bootFit"]["status"], 0) + 1
        print(f"  [{sid}] " + (" · ".join(f"{boot_label({'status': k})} {n[k]}" for k in ("fits", "heel", "remount", "unknown") if n.get(k)) or "no open pairs with bindings"))


# v2.15.1: the largest Craigslist OR query the cloud reader has read: 6 keywords, 139 characters URL-encoded (Carvers
# on Dec 16). One of 8 keywords failed on Dec 17, and 4 queries per area (24 reads) hit the reader's rate limit on Dec 22.
CL_QUERY_MAX_WORDS, CL_QUERY_MAX_CHARS = 6, 140


def craigslist_groups(ss, due):
    """The Craigslist OR queries for the due table searches: each search's keywords, phrases quoted, with searches
    packed together while a query stays within CL_QUERY_MAX_WORDS and CL_QUERY_MAX_CHARS, so a read covers more
    than one search (v2.15.1). A search too big to share keeps a query of its own. Returns [(search ids, words)]
    in searches.json order."""
    from urllib.parse import quote
    own = []
    for sid, x in ss.items():
        if sid in due and fair_rows(x):
            own.append((sid, [f'"{k}"' if " " in k else k for k in fair_queries(fair_rows(x))]))
    size = lambda words: len(quote("(" + "|".join(words) + ")"))
    groups = []  # [ [search ids], [words] ], biggest search first so the small ones fill the gaps
    for sid, words in sorted(own, key=lambda t: (-size(t[1]), [s for s, _ in own].index(t[0]))):
        for g in groups:
            both = g[1] + [w for w in words if w not in g[1]]
            if len(both) <= CL_QUERY_MAX_WORDS and size(both) <= CL_QUERY_MAX_CHARS:
                g[0].append(sid)
                g[1] = both
                break
        else:
            groups.append([[sid], list(words)])
    order, words_of = [s for s, _ in own], dict(own)
    out = []
    for sids, _ in groups:
        sids = sorted(sids, key=order.index)  # the words in searches.json order, each once
        out.append((sids, list(dict.fromkeys(w for s in sids for w in words_of[s]))))
    return sorted(out, key=lambda g: order.index(g[0][0]))


def exclude_words(s):
    return [w.strip() for w in str((s or {}).get("exclude") or "").split(",") if w.strip()]


def match_title(st, title, year=None, length=None):
    """Dry run for one title: every table search's verdict, as a list of dicts. Changes nothing."""
    nums = st.rules().get("numbers", {})
    out = []
    for sid, s in st.searches().items():
        rows = fair_rows(s)
        if not rows:
            continue
        l = {"title": title}
        if year is not None:
            l["year"] = year
        if length is not None:
            l["specs"] = {"lengthCm": length}
        fill_specs(l, s)
        m = fair_match(l, s, rows)
        thr = (num(s.get("dealPct")) if num(s.get("dealPct")) is not None else nums.get("dealPctDefault", 15)) / 100
        res = {"search": sid, "name": s.get("name"), "match": False, "named": bool(m.get("named")), "why": "", "row": None,
               "fair": None, "dealAt": None, "alt": None, "leadAt": None, "basis": None, "unknown": m.get("unknown") or [], "specs": l.get("specs") or {}}
        junk = next((w for w in exclude_words(s) if phrase_at(w, _flat(_toks(title)))), None)
        lim = spec_outside(l, s)
        if not m.get("named"):
            res["why"] = "names no model on its table"
        elif m["row"] == "none":
            res["why"] = str(m["basis"]).replace("No fair-price row: ", "")
        elif junk:
            res["why"] = f'"{junk}" is one of the search\'s exclude words'
        elif m["row"] is None:
            res["why"] = "the table has no price for it"
        elif lim:
            res["why"] = "outside the search's limits: " + ", ".join(lim)
        else:
            res.update(match=True, row=m["row"], fair=m["price"], dealAt=round(m["price"] * (1 - thr), 2), basis=m["basis"],
                       holds=table_holds(l, s, m, None, None))  # v2.13: what must be known before it can alert
            if m.get("alt"):
                res.update(alt=m["alt"], leadAt=round(m["alt"] * (1 - thr), 2))
        out.append(res)
    return out


def guide_for(st, ski):
    return next((g for g in st.graphics() if fold(g["ski"]).strip() == fold(ski).strip()), None)


def graphics_for(st, l, s):
    """The year guide's entry for a listing of a table search: its model on the list, by the row it matches or, when it
    fits none, by the model its title names."""
    rows = fair_rows(s)
    if not rows:
        return None
    rid = (fair_match(l, s, rows) or {}).get("row")
    raw = next((r["raw"] for r in rows if r["id"] == rid), None)
    if raw is None:
        hits = _kw_hits(rows, _flat(_toks(ski_part(l.get("title")))))
        raw = hits[0][0]["raw"] if hits else None
    return guide_for(st, raw.get("ski")) if raw else None


def cmd_graphics(st, argv):
    """graphics: the models in the year guide. graphics <listing id | model>: that model's looks, year by year."""
    models = st.graphics()
    if not models:
        die(f"graphics: {GRAPHICS} is missing or empty; settle the year from the ad or two web look-ups instead")
    if not argv:
        print(f"{GRAPHICS}: {len(models)} models. `ds graphics <listing id>` or `ds graphics \"<model>\"` shows one model's looks.")
        for g in models:
            print(f"  {g['ski']}: " + ", ".join(span_text(*k["years"]) for k in g.get("looks") or []))
        return
    q = " ".join(argv)
    l = st.all_listings().get(q)
    if l:
        g = graphics_for(st, l, st.searches().get(l.get("searchId")))
        if not g:
            die(f"graphics: the year guide has no entry for {l.get('title')!r}; settle the year from the ad or two web look-ups instead")
        print(f"{l['id']}: {l.get('title')} · year now: {years_text(model_years(l))}")
        for i, u in enumerate((l.get("photoUrls") or [l["cardPhoto"]] if l.get("photoUrls") or l.get("cardPhoto") else [])[:12], start=1):
            print(f"  ad photo {i}: {u}")
    else:
        want = set(fold(q).split())
        found = [g for g in models if want <= set(fold(g["ski"]).split())]
        if len(found) != 1:
            die(f"graphics: {q!r} is not a listing id and " + (f"fits {', '.join(g['ski'] for g in found)}" if found else "names no model in the year guide")
                + ". Models: " + ", ".join(g["ski"] for g in models))
        g = found[0]
    rows = [r for r in FAIR_ROWS if fold(r["raw"].get("ski")).strip() == fold(g["ski"]).strip()]
    print(f"YEAR GUIDE, {g['ski']}." + (f" {g['note']}" if g.get("note") else ""))
    for k in g.get("looks") or []:
        lo, hi = k["years"]
        on = sorted({money(r["fair"]) for r in rows if r["years"] and r["years"][0] <= hi and r["years"][1] >= lo})
        print(f"  {span_text(lo, hi)}: {k.get('topsheet')}" + (f"; base {k['base']}" if k.get("base") else "")
              + (f" [{k['build']}]" if k.get("build") else f" [fair {' or '.join(on)}]" if on else " [not on the list]"))
        if k.get("tell"):
            print("      tell: " + k["tell"])
        for u in k.get("images") or []:
            print("      " + u)
    print('Send what the photos show as "yearSpan": [first, last] with ds upsert, one year as [2023, 2023]. A look that fits none of '
          "these: send no yearSpan, send \"yearLook\": \"<what you see>\" (v2.19, keeps it off the years queue) and name it in the run note.")


def cmd_match(st, argv):
    if not FAIR_ROWS:
        die(f"match: {FAIR} has no rows")
    opts = {}
    for flag in ("--year", "--length"):
        if flag in argv:
            i = argv.index(flag)
            opts[flag] = num(argv[i + 1]) if i + 1 < len(argv) else None
            del argv[i:i + 2]
    as_json = "--json" in argv
    argv = [a for a in argv if a != "--json"]
    if not argv:
        die('match "<title>" [--year Y] [--length L] [--json]   or   match -   (one title per line)')
    titles = [t.strip() for t in sys.stdin.read().splitlines() if t.strip()] if argv[0] == "-" else [" ".join(argv)]
    year = int(opts["--year"]) if opts.get("--year") is not None else None
    length = int(opts["--length"]) if opts.get("--length") is not None else None
    allres = [(t, match_title(st, t, year, length)) for t in titles]
    if as_json:
        print(json.dumps([{"title": t, "results": r} for t, r in allres], indent=1, ensure_ascii=False))
        return
    for t, res in allres:
        hits = [r for r in res if r["match"]]
        if len(titles) > 1:
            if hits:
                print(f"{t} -> " + "; ".join(f"{r['search']} | {r['row']} | fair {money(r['fair'])} | deal at {money(r['dealAt'])} or less"
                                             + (f" | YEAR UNKNOWN, lead at {money(r['leadAt'])} or less" if r["alt"] else "")
                                             + (" | HOLD until known: " + ", ".join(HOLD_TEXT[h] for h in r["holds"]) if r.get("holds") else "") for r in hits)
                      + (" | CLASH: more than one search" if len(hits) > 1 else ""))
            else:
                why = "; ".join(f"{r['search']}: {r['why']}" for r in res if r["named"]) or "names no model on the table"
                print(f"{t} -> no match ({why})")
            continue
        print(t)
        for r in res:
            if r["match"]:
                print(f"  {r['search']:10} MATCH  {r['row']} · {r['basis']} · fair {money(r['fair'])} · deal at {money(r['dealAt'])} or less"
                      + (f" · year unknown: the newer version's fair is {money(r['alt'])}, so a lead at {money(r['leadAt'])} or less" if r["alt"] else "")
                      + (" · no alert until the ad or photos show " + ", ".join(HOLD_TEXT[h] for h in r["holds"]) if r.get("holds") else ""))
            else:
                print(f"  {r['search']:10} no     {r['why']}")
        print("-> " + (", ".join(r["search"] for r in hits) + (" (CLASH: a title should land in one search; fix the table's exclude words)" if len(hits) > 1 else "") if hits else "no match"))


def cmd_signs(st, argv):
    """v2.12.1: the LIVE TEST signs from rules.json liveCheck, for every site or one."""
    cfg = live_cfg(st.rules())
    if not cfg:
        print("No liveCheck in rules.json: the live test is off.")
        return
    sites = (cfg.get("sites") or {})
    ids = argv[:1] or sorted(set(sites) | set(st.sites()))
    print("LIVE TEST (rules " + str(st.rules().get("version") or "") + "): look for a gone sign first (ds gone); else quote a live sign as \"live\" in ds upsert.")
    print("  any site, gone: " + ", ".join(cfg.get("goneWords") or []) + "; never proof of live: " + ", ".join(cfg.get("notLive") or []))
    for sid in ids:
        sc = sites.get(sid) or {}
        live = ", ".join(sc.get("live") or []) or "the control that buys it or contacts the seller"
        line = f"  {sid:<14} live ({'one of these' if sc.get('strict') and sc.get('live') else 'e.g.'}): {live}"
        if sc.get("gone"):
            line += " | gone: " + ", ".join(sc["gone"])
        if sc.get("notLive"):
            line += " | not proof: " + ", ".join(sc["notLive"])
        print(line)
        if sc.get("note"):
            print("                 " + sc["note"])


def parse_json_arg(a):
    if a == "-":
        return json.load(sys.stdin)
    if a.startswith("@"):
        with open(a[1:]) as f:
            return json.load(f)
    return json.loads(a)


def main():
    global COLLECTOR
    argv = sys.argv[1:]
    root = find_data(argv)
    st = Store(root)
    set_kinds(st.rules())
    set_fair(st.fair())
    set_boot(st.rules())
    if not COLLECTOR and os.path.exists(st.path(".ds-collector")):
        COLLECTOR = open(st.path(".ds-collector")).read().strip()
    if not argv or argv[0] in ("help", "-h", "--help"):
        print(__doc__)
        return
    c, a = argv[0], argv[1:]
    need = {"get": 1, "score": 1, "zip": 1, "city": 1, "dist": 4, "upsert": 1, "check": 2, "gone": 1,
            "alerted": 1, "watchsent": 1, "route": 3, "site": 2, "search": 2, "run": 1, "unpaste": 1, "listings": 1}
    if len(a) < need.get(c, 0):
        die(usage(c))
    try:
        dispatch(st, c, a)
    except json.JSONDecodeError as e:
        die(f"{c}: that JSON doesn't parse ({e}). {usage(c)}")


def usage(c):
    """The command's line from the list at the top of this file."""
    for ln in __doc__.splitlines():
        t = ln.strip()
        if re.search(r"(^|[;|]\s*)" + re.escape(c) + r"\b", t):
            return "usage: ds.py " + re.sub(r"\s{2,}", "   # ", t)
    return "run ds.py help for the list of commands"


def dispatch(st, c, a):
    if c == "summary":
        cmd_summary(st)
    elif c == "listings":
        cmd_listings(st, a)
    elif c == "get":
        L = st.all_listings()
        print(json.dumps(L.get(a[0]) or die(f"no listing {a[0]}"), indent=1, ensure_ascii=False))
    elif c == "score":
        cmd_score(st, a[0])
    elif c == "queue":
        cmd_queue(st, a)
    elif c == "zip":
        print(json.dumps(zip_coords(a[0])))
    elif c == "city":
        print(json.dumps(city_coords(a[0])))
    elif c == "dist":
        if "--zip" not in a:
            die("dist <lat> <lng> --zip <the search's zip>")
        z = a[a.index("--zip") + 1]
        d = miles_between(zip_coords(z), [float(a[0]), float(a[1])])
        print("null" if d is None else round(d))
    elif c == "upsert":
        items = parse_json_arg(a[0])
        bad = live_refusals(st, items)  # v2.12.1: nothing in the batch is stored while one opened ad fails the live test
        if bad:
            die("upsert refused, nothing stored:\n  " + "\n  ".join(bad))
        record(st, "upsert", {"items": items})
    elif c == "signs":
        cmd_signs(st, a)
    elif c == "graphics":
        cmd_graphics(st, a)
    elif c == "check":
        chk = parse_json_arg(a[1])
        bad = check_problem(st, a[0], chk)  # v2.17: a ski photo check without the pair's condition is not saved
        if bad:
            die(f"check refused for {a[0]}, nothing saved: {bad}")
        record(st, "check", {"id": a[0], "check": chk})
    elif c == "gone":
        record(st, "gone", {"id": a[0], "note": a[1] if len(a) > 1 else None})
    elif c == "alerted":
        why = alert_refusal(st, a[0])  # v2.13: only a deal that is ready to email can be marked emailed
        if "--check" in a:
            if why:
                die(f"{a[0]}: NOT ready to email: {why}. Leave it out of the email.")
            print(f"{a[0]}: ready to email")
            return
        if why:
            die(f"alerted refused for {a[0]}: {why}. It should not have been emailed; say so in the run note.")
        record(st, "alerted", {"id": a[0], "when": a[1] if len(a) > 1 else None})
    elif c == "watchsent":
        record(st, "watchsent", {"ids": list(a)})
    elif c == "route":
        route = parse_json_arg(a[2])
        if COLLECTOR and a[0] == COLLECTOR and isinstance(route, dict):
            route = scope_route(st, a[0], a[1], route)
        record(st, "route", {"collector": a[0], "site": a[1], "route": route})
    elif c == "site":
        record(st, "site", {"site": a[0], "facts": parse_json_arg(a[1])})
    elif c == "search":
        patch = parse_json_arg(a[1])
        if COLLECTOR and isinstance(patch, dict) and set(patch) & {"active", "everyDays", "activeSince", "runRequest"}:
            die("search: active, everyDays, activeSince and runRequest are Cameron's on/off switch, frequency and Run now button; collectors never change them")
        record(st, "search", {"id": a[0], "patch": patch})
    elif c == "run":
        run = parse_json_arg(a[0])
        if COLLECTOR and isinstance(run, dict) and run.get("searchId"):
            sid = run["searchId"]
            if sid not in st.searches():
                die(f"run: no search {sid}")
            plan = run_plan(st)
            exempt = run.get("skipped") is True or SKIP_NOTE.search(str(run.get("note") or "")) or re.match(r"\s*(rules v[\d.]+:\s*)?repeat start", str(run.get("note") or ""), re.I)
            if sid not in plan["due"] and not exempt:
                why = (plan["info"].get(sid) or {}).get("why") or "not due"
                die(f"run: {sid} is {'off' if why == 'off' else 'not due this run (' + why + ')'}. Write run records only for the searches ds due lists, and don't search the others.")
            # v2.10: the run that answers Cameron's Run now request says so, so the page can show it.
            if sid in plan["due"] and (plan["info"].get(sid) or {}).get("asked") and not exempt:
                run.setdefault("runNow", True)
        record(st, "run", {"run": run})
    elif c == "due":
        cmd_due(st, a)
    elif c == "starts":
        cmd_starts(st, a)
    elif c == "started":
        cmd_started(st, a)
    elif c == "runnow":
        cmd_runnow(st, a)
    elif c == "beat":
        cmd_beat(st, a)
    elif c == "unpaste":
        record(st, "unpaste", {"id": a[0]})
    elif c == "specs":
        record(st, "specs", {"id": a[0] if a else None})
    elif c == "prices":
        cmd_prices(st, a)
    elif c == "boot":
        cmd_boot(st, a)
    elif c == "match":
        cmd_match(st, a)
    elif c == "commit":
        commit(st, a[0] if a else "update")
    elif c == "pull":
        pull(st)
    else:
        die(f"unknown command {c}; run ds.py help")


if __name__ == "__main__":
    main()
