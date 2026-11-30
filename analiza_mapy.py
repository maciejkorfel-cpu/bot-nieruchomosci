"""
Analiza położenia działki na mapie – dla wyszukiwań z sekcją `mapa:` w config.yaml.

Skąd bot bierze położenie (od najdokładniejszego):
  1. numer działki z ogłoszenia  -> rządowa usługa ULDK (GUGiK) zwraca dokładnie tę działkę,
  2. współrzędne podane przez portal (Otodom, OLX, JSON-LD) – gdy portal oznacza je jako dokładne,
  3. ulica z ogłoszenia -> geokodowanie (Google Maps, gdy jest klucz GOOGLE_MAPS_KEY; inaczej OpenStreetMap),
  4. sama miejscowość -> położenie przybliżone (wtedy liczy się tylko opis ogłoszenia).

Co sprawdza w otoczeniu (OpenStreetMap / Overpass – darmowe, bez klucza):
  - odległość do głównej drogi (krajowa, wojewódzka, powiatowa / główna ulica),
  - zabudowę w promieniu (bloki i wszystkie budynki) – „osiedle”,
  - sklepy sieciowe w okolicy (konkurencja) i liczbę sklepów/usług tuż obok.
"""
import html as htmllib
import json
import logging
import math
import os
import re
import time
from urllib.parse import quote, quote_plus

import requests

log = logging.getLogger("bot")

UA = {"User-Agent": "bot-nieruchomosci/1.0 (github.com/maciejkorfel-cpu/bot-nieruchomosci)"}
OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
ULDK = "https://uldk.gugik.gov.pl/"

ROAD_NAMES = {
    "trunk": "droga krajowa (2 jezdnie)",
    "primary": "droga krajowa",
    "secondary": "droga wojewódzka",
    "tertiary": "droga powiatowa / główna ulica",
}
ROAD_REF = {"trunk": "DK", "primary": "DK", "secondary": "DW", "tertiary": ""}

DOKLADNE = ("działka", "dokładne", "adres")   # poziomy, przy których mapa decyduje
PRZYBLIZONE = ("ulica",)                      # mapa liczona, ale oznaczona do sprawdzenia


# ---------------------------------------------------------------- położenie z ogłoszenia
def in_pl(lat, lon):
    return lat is not None and lon is not None and 48.9 <= lat <= 55.0 and 14.0 <= lon <= 24.3


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


TERYT_RE = re.compile(r"\b(\d{6}_\d\.\d{4}(?:_[A-Z]{2,3})?\.\d{1,5}(?:/\d{1,4})?)\b")
NR_RE = re.compile(
    r"(?:nr|numer(?:ze)?|numerem)\.?\s*(?:ewid(?:\.|encyjn\w*)?\s*)?(?:działki|dzialki|dz\.)?\s*:?\s*"
    r"(\d{1,5}/\d{1,4}|\d{2,5})\b", re.I)
NR2_RE = re.compile(r"(?:działk[aię]|dzialk[aie]|dz\.)\s*(?:nr|numer)?\.?\s*(?:ewid\w*\.?\s*)?(\d{1,5}/\d{1,4})\b", re.I)
OBREB_RE = re.compile(r"obr[ęe]b(?:ie)?\s*(?:ewid\w*\.?\s*)?(?:nr\s*\d+\s*)?:?\s*"
                      r"([A-ZŁŚŻŹĆ][a-ząćęłńóśźż\-]+(?:[ \-][A-ZŁŚŻŹĆ][a-ząćęłńóśźż]+)?)")
STREET_RE = re.compile(
    r"\bul(?:\.|ica|icy|icą)\s+([A-ZŁŚŻŹĆ0-9][\wąćęłńóśźżĄĆĘŁŃÓŚŹŻ\.\-]*"
    r"(?:\s+[A-ZŁŚŻŹĆ][\wąćęłńóśźż\-]*){0,2})")


def find_parcel(raw):
    """Zwraca (pełny identyfikator TERYT | None, numer działki | None, obręb | None)."""
    raw = raw or ""
    m = TERYT_RE.search(raw)
    if m:
        return m.group(1), None, None
    nr = None
    m = NR2_RE.search(raw) or NR_RE.search(raw)
    if m and "/" in m.group(1) or (m and re.search(r"działk|dzialk|ewid", m.group(0), re.I)):
        nr = m.group(1)
    ob = OBREB_RE.search(raw)
    return None, nr, (ob.group(1) if ob else None)


def find_street(raw):
    m = STREET_RE.search(raw or "")
    return m.group(1).strip(" .,-") if m else None


# ---------------------------------------------------------------- ULDK (ewidencja gruntów)
def _wkt_points(wkt):
    nums = re.findall(r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)", wkt or "")
    return [(float(y), float(x)) for x, y in nums]   # (lat, lon)


def _poly_area_m2(pts):
    if len(pts) < 3:
        return None
    lat0 = sum(p[0] for p in pts) / len(pts)
    xy = [_xy(p[0], p[1], lat0) for p in pts]
    s = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(xy, xy[1:] + xy[:1]))
    return abs(s) / 2


def _uldk(params, near=None):
    params = dict(params, result="id,region,commune,geom_wkt", srid="4326")
    try:
        r = requests.get(ULDK, params=params, headers=UA, timeout=25)
        lines = [ln for ln in r.text.strip().splitlines() if ln.strip()]
    except Exception as ex:
        log.info("    ULDK niedostępne: %s", ex)
        return None
    if not lines or lines[0].strip().startswith("-1"):
        return None
    cands = []
    for ln in lines[1:]:
        parts = ln.split("|")
        if len(parts) < 4:
            continue
        pts = _wkt_points(parts[3].split(";")[-1])
        if len(pts) > 1 and pts[0] == pts[-1]:
            pts = pts[:-1]   # WKT powtarza pierwszy punkt na końcu
        if not pts:
            continue
        lat = sum(p[0] for p in pts) / len(pts)
        lon = sum(p[1] for p in pts) / len(pts)
        cands.append({"id": parts[0], "obreb": parts[1], "gmina": parts[2],
                      "lat": lat, "lon": lon, "area": _poly_area_m2(pts)})
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    if near:   # kilka działek o tym numerze – bierzemy najbliższą miejscowości z ogłoszenia (do 15 km)
        best = min(cands, key=lambda c: _dist(near[0], near[1], c["lat"], c["lon"]))
        if _dist(near[0], near[1], best["lat"], best["lon"]) < 15000:
            return best
    return None


def uldk_by_id(ident, near=None):
    return _uldk({"request": "GetParcelByIdOrNr", "id": ident}, near)


def uldk_by_xy(lat, lon):
    return _uldk({"request": "GetParcelByXY", "xy": f"{lon},{lat},4326"})


# ---------------------------------------------------------------- geokodowanie
def geocode(query):
    """Zwraca (lat, lon, poziom) albo None. Google, gdy jest klucz; inaczej OpenStreetMap (Nominatim)."""
    key = os.getenv("GOOGLE_MAPS_KEY")
    try:
        if key:
            r = requests.get("https://maps.googleapis.com/maps/api/geocode/json",
                             params={"address": query, "key": key, "region": "pl", "language": "pl",
                                     "components": "country:PL"}, timeout=20).json()
            res = (r.get("results") or [None])[0]
            if not res:
                return None
            g = res["geometry"]
            types = set(res.get("types") or [])
            if g.get("location_type") in ("ROOFTOP", "RANGE_INTERPOLATED") or types & {"street_address", "premise"}:
                lvl = "adres"
            elif "route" in types:
                lvl = "ulica"
            else:
                lvl = "miejscowość"
            return g["location"]["lat"], g["location"]["lng"], lvl
        time.sleep(1.1)   # zasady Nominatim: max 1 zapytanie na sekundę
        r = requests.get("https://nominatim.openstreetmap.org/search",
                         params={"q": query, "format": "jsonv2", "countrycodes": "pl", "limit": 1},
                         headers=UA, timeout=20).json()
        if not r:
            return None
        res = r[0]
        cat, typ = res.get("category") or res.get("class"), res.get("addresstype") or res.get("type")
        if typ in ("house", "building") or cat == "building":
            lvl = "adres"
        elif cat == "highway" or typ == "road":
            lvl = "ulica"
        else:
            lvl = "miejscowość"
        return float(res["lat"]), float(res["lon"]), lvl
    except Exception as ex:
        log.info("    geokodowanie nieudane (%s): %s", query, ex)
        return None


# ---------------------------------------------------------------- geometria
def _xy(lat, lon, lat0):
    R = 6371000.0
    return math.radians(lon) * R * math.cos(math.radians(lat0)), math.radians(lat) * R


def _dist(lat1, lon1, lat2, lon2):
    a = _xy(lat1, lon1, lat1)
    b = _xy(lat2, lon2, lat1)
    return math.hypot(a[0] - b[0], a[1] - b[1])


def dist_to_line(lat, lon, geom):
    p = _xy(lat, lon, lat)
    pts = [_xy(g["lat"], g["lon"], lat) for g in geom or []]
    if not pts:
        return float("inf")
    if len(pts) == 1:
        return math.hypot(p[0] - pts[0][0], p[1] - pts[0][1])
    best = float("inf")
    for a, b in zip(pts, pts[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = dx * dx + dy * dy
        t = 0 if L == 0 else max(0, min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L))
        best = min(best, math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy)))
    return best


# ---------------------------------------------------------------- otoczenie (OpenStreetMap)
def overpass(query):
    for url in OVERPASS:
        try:
            r = requests.post(url, data={"data": query}, headers=UA, timeout=60)
            if r.status_code == 200:
                return r.json()
            log.info("    Overpass %s: HTTP %s", url, r.status_code)
        except Exception as ex:
            log.info("    Overpass %s: %s", url, ex)
        time.sleep(2)
    return None


def surroundings(lat, lon, m):
    r_road = int(m.get("droga_szukaj_m", 300))
    r_os = int(m.get("osiedle_promien_m", 500))
    r_shop = int(m.get("sklepy_promien_m", 1000))
    r_usl = int(m.get("uslugi_promien_m", 300))
    q = f"""[out:json][timeout:50];
way(around:{r_road},{lat},{lon})[highway~"^(trunk|primary|secondary|tertiary)$"][motorroad!=yes];
out tags geom;
way(around:{r_os},{lat},{lon})[building=apartments];
out count;
way(around:{r_os},{lat},{lon})[building];
out count;
nwr(around:{r_shop},{lat},{lon})[shop~"^(supermarket|convenience|discount)$"];
out tags center;
nwr(around:{r_usl},{lat},{lon})[shop];
out count;
"""
    data = overpass(q)
    if data is None:
        return None
    phase, counts, roads, shops = 0, [], [], []
    for el in data.get("elements", []):
        if el.get("type") == "count":
            counts.append(int((el.get("tags") or {}).get("total", 0)))
            phase += 1
            continue
        if phase == 0 and el.get("geometry"):
            t = el.get("tags") or {}
            hw = t.get("highway")
            ref = (t.get("ref") or "").split(";")[0].strip()
            if ref and ROAD_REF.get(hw) and not ref.upper().startswith(("DK", "DW", "S")):
                ref = ROAD_REF[hw] + ref
            roads.append({"dist": dist_to_line(lat, lon, el["geometry"]), "klasa": hw,
                          "opis": ROAD_NAMES.get(hw, hw), "ref": ref, "nazwa": t.get("name") or ""})
        elif phase == 2:
            t = el.get("tags") or {}
            c = el.get("center") or el
            if "lat" in c:
                shops.append({"nazwa": t.get("brand") or t.get("name") or t.get("shop"),
                              "dist": _dist(lat, lon, c["lat"], c["lon"])})
    roads.sort(key=lambda x: x["dist"])
    shops.sort(key=lambda x: x["dist"])
    counts += [0] * (3 - len(counts))
    return {"roads": roads, "bloki": counts[0], "budynki": counts[1], "uslugi": counts[2], "sklepy": shops}


# ---------------------------------------------------------------- słowa w opisie
def _words(text, words):
    hits = []
    for w in words or []:
        if w.startswith("re:"):
            m = re.search(w[3:], text)
            if m:
                hits.append(m.group(0).strip())
        elif w.lower() in text:
            hits.append(w.strip())
    return hits


# ---------------------------------------------------------------- główna funkcja
def analyze(o, m):
    """o – oferta z parse_offer, m – sekcja `mapa` z configu. Zwraca słownik z wynikiem i ok/why."""
    core = o.get("core") or ""
    raw = o.get("raw") or ""
    geo = o.get("geo") or {}
    res = {"lat": None, "lon": None, "poziom": None, "zrodlo": None, "dzialka": None, "env": None,
           "txt_droga": _words(core, m.get("droga_slowa")),
           "txt_osiedle": _words(core, m.get("osiedle_slowa")),
           "txt_plan": _words(core, m.get("plan_slowa"))}
    near = (geo["lat"], geo["lon"]) if in_pl(geo.get("lat"), geo.get("lon")) else None

    # 1) numer działki -> ULDK
    teryt, nr, obreb = find_parcel(raw)
    parcel = None
    if teryt:
        parcel = uldk_by_id(teryt, near)
    elif nr and (obreb or o.get("city")):
        for place in [x for x in (obreb, o.get("city")) if x]:
            parcel = uldk_by_id(f"{place} {nr}", near)
            if parcel:
                break
    if parcel:
        res.update(lat=parcel["lat"], lon=parcel["lon"], poziom="działka", zrodlo="numer działki (ewidencja)",
                   dzialka=parcel)

    # 2) dokładne współrzędne z portalu
    if not res["lat"] and near and geo.get("exact"):
        res.update(lat=near[0], lon=near[1], poziom="dokładne", zrodlo=f"pinezka z {geo.get('src', 'portalu')}")
        if m.get("szukaj_dzialki_po_wspolrzednych", True):
            res["dzialka"] = uldk_by_xy(*near)

    # 3) ulica -> geokodowanie
    if not res["lat"] and o.get("city"):
        street = o.get("street") or find_street(raw)
        if street:
            g = geocode(f"{street}, {o['city']}")
            if g and g[2] in ("adres", "ulica"):
                res.update(lat=g[0], lon=g[1], poziom=g[2], zrodlo=f"adres z ogłoszenia: ul. {street}")

    # 4) przybliżone
    if not res["lat"] and near:
        res.update(lat=near[0], lon=near[1], poziom="miejscowość", zrodlo="przybliżone (portal nie podaje dokładnie)")

    if res["poziom"] in DOKLADNE + PRZYBLIZONE:
        res["env"] = surroundings(res["lat"], res["lon"], m)

    # ---- werdykt
    env = res["env"]
    droga_ok = osiedle_ok = False
    if env:
        r = env["roads"][0] if env["roads"] else None
        droga_ok = bool(r and r["dist"] <= m.get("droga_max_m", 80))
        osiedle_ok = (env["bloki"] >= m.get("osiedle_min_blokow", 3)
                      or env["budynki"] >= m.get("osiedle_min_budynkow", 200))
    tekst_ok = bool(res["txt_droga"] or res["txt_osiedle"])
    res.update(droga_ok=droga_ok, osiedle_ok=osiedle_ok, tekst_ok=tekst_ok)

    if env:
        ok = droga_ok or osiedle_ok or tekst_ok
        why = "ok" if ok else "mapa: daleko od głównej drogi i poza osiedlem"
    else:
        ok = tekst_ok or bool(m.get("przyblizone_wysylaj", False))
        why = "ok" if ok else "położenie przybliżone, a opis nie wspomina o głównej drodze ani osiedlu"
    if ok and m.get("tylko_przy_drodze") and not (droga_ok or res["txt_droga"]):
        ok, why = False, "nie przy głównej drodze"
    res["ok"], res["why"] = ok, why
    return res


# ---------------------------------------------------------------- wiadomość na Telegram
def _m(n):
    return f"{n:,.0f}".replace(",", " ")


def message(o, search_name, a, mcfg=None):
    e = htmllib.escape
    mcfg = mcfg or {}
    lines = []
    if a["txt_plan"]:
        lines.append("⭐ <b>Opis wskazuje na funkcję usługową / handlową</b>")
    lines.append(f"🏗 <b>{e((o.get('title') or '')[:200])}</b>")
    nums = []
    if o.get("price"):
        nums.append(_m(o["price"]) + " zł")
    if o.get("area"):
        nums.append(_m(o["area"]) + " m²")
    if o.get("price") and o.get("area"):
        nums.append(_m(o["price"] / o["area"]) + " zł/m²")
    if nums:
        lines.append("💰 " + " · ".join(nums))

    poziom = a.get("poziom")
    znak = {"działka": "✅", "dokładne": "✅", "adres": "✅", "ulica": "⚠️", "miejscowość": "⚠️"}.get(poziom, "❓")
    miejsce = ", ".join(x for x in (o.get("city"), o.get("street")) if x) or "?"
    lines.append(f"📍 {e(miejsce)} — położenie: {znak} {e(a.get('zrodlo') or 'nieznane')}")
    if poziom in ("ulica", "miejscowość"):
        lines.append("   <i>położenie przybliżone – sprawdź na mapie</i>")
    d = a.get("dzialka")
    if d:
        pw = f", ok. {_m(d['area'])} m² wg ewidencji" if d.get("area") else ""
        lines.append(f"📐 Działka ewid. {e(d['id'])} ({e(d.get('obreb') or '')}{pw})")

    env = a.get("env")
    if env:
        if env["roads"]:
            r = env["roads"][0]
            nazwa = " ".join(x for x in (r["ref"], r["nazwa"]) if x)
            lines.append(f"🛣 {_m(r['dist'])} m od: {e(r['opis'])}" + (f" ({e(nazwa)})" if nazwa else "")
                         + (" ✅" if a["droga_ok"] else ""))
        else:
            lines.append(f"🛣 brak głównej drogi w promieniu {mcfg.get('droga_szukaj_m', 300)} m")
        lines.append(f"🏘 W promieniu {mcfg.get('osiedle_promien_m', 500)} m: {env['bloki']} bloków, "
                     f"{env['budynki']} budynków" + (" ✅ osiedle" if a["osiedle_ok"] else ""))
        lines.append(f"🏬 Sklepy/usługi do {mcfg.get('uslugi_promien_m', 300)} m: {env['uslugi']}")
        if env["sklepy"]:
            top = ", ".join(f"{e(str(s['nazwa']))} {_m(s['dist'])} m" for s in env["sklepy"][:5])
            lines.append(f"🛒 Konkurencja do {mcfg.get('sklepy_promien_m', 1000)} m: {top}")
        else:
            lines.append(f"🛒 Brak sklepów sieciowych do {mcfg.get('sklepy_promien_m', 1000)} m")
    elif poziom in ("działka", "dokładne", "adres", "ulica"):
        lines.append("🛣 Analiza mapy chwilowo niedostępna")

    txt = sorted(set(a["txt_droga"] + a["txt_osiedle"] + a["txt_plan"]))
    if txt:
        lines.append("📝 Z opisu: " + ", ".join(f"„{e(t)}”" for t in txt[:6]))

    links = []
    if a.get("lat"):
        ll = f"{a['lat']:.6f},{a['lon']:.6f}"
        links.append(f'<a href="https://www.google.com/maps/search/?api=1&query={ll}">Google Maps</a>')
        links.append(f'<a href="https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={ll}">Street View</a>')
    elif o.get("city"):
        links.append(f'<a href="https://www.google.com/maps/search/?api=1&query={quote_plus(o["city"])}">Google Maps</a>')
    if d:
        links.append(f'<a href="https://mapy.geoportal.gov.pl/imap/Imgp_2.html?identifyParcel={quote(d["id"])}">Geoportal</a>')
    if links:
        lines.append("🗺 " + " · ".join(links))
    lines.append(f"🔗 {e(o.get('portal') or '')} · {e(search_name)}\n{o['url']}")
    return "\n".join(lines)
