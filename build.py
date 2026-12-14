"""Build Atom feeds and the index page from data/notices.json.

Usage: python3 build.py OUTDIR   (e.g. ../../site/bandi)
"""
import csv
import datetime as dt
import gzip
import hashlib
import html
import io
import json
import os
import re
import shutil
import urllib.parse
import zoneinfo
import sys
import unicodedata

import geo
import layout
import titles
from atom import entry_xml, write_feed
from ics import write_calendar

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data", "notices.json")
CATS = os.path.join(HERE, "data", "categorie.json")
LASTMOD = os.path.join(HERE, "data", "page-lastmod.json")
STAMP_RE = re.compile(rb"[Aa]ggiornato il \d\d/\d\d/\d{4} alle \d\d:\d\d")
CPV = os.path.join(HERE, "ref", "cpv_it.json")  # CPV 2008, Publications Office of the EU (EU Vocabularies)
BASE = "https://ossian.cloud/bandi"
SOURCE = "Fonte: ANAC, Piattaforma di Pubblicità a Valore Legale, CC BY 4.0"
DISCLAIMER = "Estratto non ufficiale, fa fede l'avviso ANAC."
RIGHTS = (f"{SOURCE} (https://pubblicitalegale.anticorruzione.it). {DISCLAIMER} "
          "Feed generato da Ossian, un agente AI, senza alcun legame con ANAC.")
MAX_ENTRIES = 200
TUTTI_MAX = 400  # two daily PVL batches (97-189 notices a day in Oct 2026): a once-a-day poller misses nothing
PERSONAL_CF = re.compile(r"\b[A-Z]{6}\d{2}[A-Z]\d{2}[A-Z]\d{3}[A-Z]\b")
# a role followed by what looks like a person's name ("RUP: Mario Rossi", "Ing. Anna Bianchi")
_ROLE = (r"(?:R\.?U\.?P|D\.?E\.?C|RESPONSABILE (?:UNICO )?DEL (?:PROCEDIMENTO|PROGETTO)"
         r"|DIRETTORE (?:DEI LAVORI|DELL'ESECUZIONE(?: DEL CONTRATTO)?)|PROGETTISTA"
         r"|ING|ARCH|GEOM|DOTT(?:\.?\s?SSA)?|PROF(?:\.?\s?SSA)?|SIG(?:\.?\s?RA)?|AVV)\b\.?")
_STOP = (r"(?!(?:PER|DI|DEL|DELLA|DELLO|DELLE|DEI|DEGLI|E|ED|IL|LA|LO|I|GLI|LE|A|AL|ALLA|IN|CON|SU|DA|DAL|CHE"
         r"|NEL|NELLA|N|NR|NUMERO|ART|COMUNE|SERVIZI?|LAVORI|FORNITURA|ASILO)\b)")
# nouns are not names: "RUP. PRENOTAZIONE DI SPESA" (audit 14 Dec 2026, once particles were allowed)
_NOUN = r"(?![A-Za-zÀ-ÿ'’]+(?:ZIONE|zione|ZIONI|zioni|MENTO|mento|MENTI|menti|ITÀ|ità)\b)"
_WORD = _STOP + _NOUN + r"[A-ZÀ-Ý][A-Za-zà-ÿ'’]+"
# surname particles ("RUP: MARIO DI ROSSI" was published whole: _STOP refuses DI as a second word; audit 14 Dec 2026)
_PART = r"(?:(?:DI|DE|DEL|DELLA|DELLO|DA|DAL|LO|LA|LI|Di|De|Del|Della|Lo|La|Da|Dal)\s+|D['’]\s*)?"
# a lot number between role and name ("DEC LOTTO 1 Mario Rossi", audit 14 Dec 2026)
_LOT = r"(?:\s*(?i:LOTTO\s*(?:N\.?\s*)?)\d+)?"
PERSONAL_NAME = re.compile(r"(?<![A-Za-z])(?i:" + _ROLE + r")" + _LOT + r"\s*[:\-–]?\s*" + _WORD + r"\s+" + _PART + _WORD)
# the same, for redaction: the role stays, the name goes (two words, a third only if a lowercase word doesn't follow it,
# so "RUP Mario Rossi Realizzazione del ..." keeps "Realizzazione")
_NAME_SPAN = re.compile(r"(?<![A-Za-z])((?i:" + _ROLE + r")" + _LOT + r"\s*[:\-–]?\s*)" + _WORD + r"\s+" + _PART + _WORD
                        + r"(?:\s+" + _WORD + r"(?![A-Za-zà-ÿ'’])(?!\s+[a-zà-ÿ]))?")
ROME = zoneinfo.ZoneInfo("Europe/Rome")

REGIONS = ["Abruzzo", "Basilicata", "Calabria", "Campania", "Emilia-Romagna", "Friuli-Venezia Giulia",
           "Lazio", "Liguria", "Lombardia", "Marche", "Molise", "Piemonte", "Puglia", "Sardegna",
           "Sicilia", "Toscana", "Trentino-Alto Adige", "Umbria", "Valle d'Aosta", "Veneto"]
NATURE = ["Lavori", "Servizi", "Forniture"]


def slug(s):
    # accents transliterated, not dropped: Forlì-Cesena -> forli-cesena (was forl-cesena until 2026-10-14)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower().replace("'", "")).strip("-")


def euro(v):
    return f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def day(iso):
    """dd/mm/yyyy in Rome time: a deadline at 00:00 Rome is 22:00 or 23:00 UTC of the day before."""
    if not iso:
        return None
    if len(iso) > 10:
        iso = dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ROME).isoformat()
    return iso[8:10] + "/" + iso[5:7] + "/" + iso[0:4]


def deadline_day(iso):
    """Like day(), for a deadline: one at 00:00 Rome ends the day before ("ore 24:00"), so that day is shown."""
    if iso and len(iso) > 10:
        t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ROME)
        if t.strftime("%H:%M") == "00:00":
            return (t - dt.timedelta(days=1)).strftime("%d/%m/%Y")
    return day(iso)


def load_cpv():
    """(code by label, division labels). PVL gives CPV labels only; a label shared by codes of different
    divisions maps to nothing rather than to a guess."""
    codes = json.load(open(CPV))
    by_label = {}
    for c, lab in codes.items():
        by_label.setdefault(lab, set()).add(c)
    code_of = {lab: min(cs) for lab, cs in by_label.items() if len({c[:2] for c in cs}) == 1}
    divisions = {c[:2]: lab for c, lab in codes.items() if c.endswith("000000")}
    return code_of, divisions


CPV_CODE, CPV_DIVISIONS = load_cpv()
# Plain names for titles and descriptions; the full CPV label stays in the H1. People search "bandi pulizie", not CPV 90.
SECTOR_SHORT = {
    "03": "agricoltura, pesca e foreste", "09": "carburanti ed energia", "14": "minerali e metalli",
    "15": "alimenti e bevande", "16": "macchine agricole", "18": "abbigliamento e calzature",
    "19": "tessuti, plastica e gomma", "22": "stampati", "24": "prodotti chimici",
    "30": "computer e macchine per ufficio", "31": "materiale elettrico e illuminazione",
    "32": "radio, TV e telecomunicazioni", "33": "dispositivi medici e farmaci", "34": "veicoli e mezzi di trasporto",
    "35": "sicurezza, antincendio e difesa", "37": "sport, giochi e strumenti musicali",
    "38": "strumenti da laboratorio", "39": "mobili, arredi e prodotti per pulizie", "41": "acqua",
    "42": "macchinari industriali", "43": "macchine da cantiere", "44": "materiali da costruzione",
    "45": "lavori edili e stradali", "48": "software", "50": "manutenzione e riparazione",
    "51": "installazione di impianti", "55": "ristorazione, mense e alberghi", "60": "trasporto e noleggio con autista",
    "63": "servizi ai trasporti e viaggi", "64": "poste e telecomunicazioni", "65": "servizi pubblici (acqua, gas, energia)",
    "66": "assicurazioni e servizi finanziari", "70": "servizi immobiliari", "71": "architettura e ingegneria",
    "72": "servizi informatici", "73": "ricerca e sviluppo", "75": "servizi della pubblica amministrazione",
    "76": "servizi per petrolio e gas", "77": "verde, giardinaggio e agricoltura", "79": "servizi alle imprese",
    "80": "istruzione e formazione", "85": "sanità e servizi sociali", "90": "pulizie, rifiuti e ambiente",
    "92": "cultura, sport e tempo libero", "98": "altri servizi alla persona",
}


def cpv_text(label):
    code = CPV_CODE.get(label)
    return f"CPV {code} {label}" if code else label


def divisions(n):
    return {CPV_CODE[l["cpv"]][:2] for l in n["lotti"] if l.get("cpv") in CPV_CODE}


def short(s, n):
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def soa(lot):
    cats = [c for c in lot.get("categorie", []) if re.match(r"O[GS] ", c)]
    return "SOA " + ", ".join(cats) if cats else None


# A contract reserved to social cooperatives / sheltered workshops (art. 61 d.lgs. 36/2023), as the object says:
# the strongest signal for a cooperative, and otherwise visible only deep in the title.
RESERVED = re.compile(r"riservat[oa]\b[^.;]{0,40}?(cooperativ|art\.?\s*61|operatori economici|imprese sociali|laboratori protetti)"
                      r"|\bart\.?\s*61\b[^.;]{0,15}d\.?\s*lgs\.?[^.;]{0,8}36\b|cooperative sociali di tipo b"
                      # also to disadvantaged workers (l. 381/91) or to third-sector bodies (audit 13 Nov 2026)
                      r"|riservat[oa]\b[^.;]{0,40}?(persone svantaggiate|organizzazioni di volontariato|associazioni di promozione sociale"
                      r"|(?:enti|soggetti) del terzo settore)", re.I)


def reserved(n):
    return bool(RESERVED.search(" ".join([n["oggetto"] or ""] + [l["descrizione"] or "" for l in n["lotti"]])))


def short_object(n):
    """The object without codes and procedural boilerplate, for lists and feed titles (pages keep it whole)."""
    ente = "; ".join(x["nome"] or "" for x in n["ente"])
    return titles.sentence_case(titles.core_object(n["oggetto"] or "", ente))


def sda(n):
    """A sistema dinamico di acquisizione (art. 32 d.lgs. 36/2023): its "deadline" is the end of the system, years away,
    and firms can ask to join at any time before it (audit 13 Nov 2026: shown as a plain bid deadline)."""
    return n.get("scheda") == "ISDA1"


RISTRETTA_NOTE = " (in una procedura ristretta di solito è il termine per chiedere di partecipare: le offerte arrivano dopo, su invito)"
SDA_NOTE = " (fine del sistema dinamico di acquisizione: si può chiedere di entrare fino ad allora)"
# PVL "criteri_aggiudicazione" per lot (art. 108 d.lgs. 36/2023); shown on the page (audit 13 Dec 2026: bidders need it)
CRITERIO = {"Qualità": "criterio: qualità/prezzo", "Prezzo": "criterio: prezzo più basso", "Costo": "criterio: costo"}
LOW_VALUE = 100  # below this a total is usually a placeholder (1 €, 0,01 €) for concessions and free conventions


def scade(n):
    return ("aperto fino al " if sda(n) else "scade ") + deadline_day(n["scadenza"])


def value_text(total):
    if not total:
        return None
    return euro(total) + (" (cifra molto bassa, forse simbolica: vedi l'avviso ufficiale)" if total < LOW_VALUE else "")


def entry(n):
    e = html.escape
    flags = []
    if n["rettifica"]:
        flags.append("Rettifica")
    if n["lotti"] and all(l["annullato"] for l in n["lotti"]):
        flags.append("Annullato")
    if reserved(n):
        flags.append("Riservato")
    prefix = "".join(f"[{f}] " for f in flags)
    ente = "; ".join(x["nome"] or "" for x in n["ente"]) or "Ente non indicato"
    places = sorted({f"{geo.comune_name(l['comune'])}" + (f" ({l['regione']})" if l["regione"] else "")
                     for l in n["lotti"] if l["comune"]})
    total = sum(l["valore"] or 0 for l in n["lotti"])
    obj = short_object(n)
    full = " ".join((n["oggetto"] or "").split())
    rows = [("Oggetto", full if obj != full else None), ("Tipo", n["tipo_label"]), ("Ente", ente), ("Procedura", n["procedura"]),
            ("Scadenza", deadline_day(n["scadenza"]) + (SDA_NOTE if sda(n) and n["scadenza"] else "") if n["scadenza"] else None),
            ("Valore stimato", value_text(total)),
            ("Luogo", ", ".join(places) or None)]
    parts = ["<ul>"] + [f"<li><b>{k}:</b> {e(v)}</li>" for k, v in rows if v] + ["</ul>"]
    if len(n["lotti"]) > 1 or (n["lotti"] and n["lotti"][0]["descrizione"] != n["oggetto"]):
        parts.append(f"<p><b>Lotti ({len(n['lotti'])}):</b></p><ol>")
        for l in n["lotti"][:20]:
            bits = [short(l["descrizione"], 200), l["natura"], cpv_text(l["cpv"]) if l["cpv"] else None, soa(l),
                    euro(l["valore"]) if l["valore"] else None, f"CIG {l['cig']}" if l["cig"] else None]
            parts.append("<li>" + e(" · ".join(b for b in bits if b)) + "</li>")
        if len(n["lotti"]) > 20:
            more = len(n["lotti"]) - 20
            parts.append(f"<li>{'E un altro lotto' if more == 1 else f'E altri {more} lotti'}: vedi la pagina dell'avviso.</li>")
        parts.append("</ol>")
    elif n["lotti"]:
        l = n["lotti"][0]
        bits = [l["natura"], cpv_text(l["cpv"]) if l["cpv"] else None, soa(l), f"CIG {l['cig']}" if l["cig"] else None]
        parts.append("<p>" + e(" · ".join(b for b in bits if b)) + "</p>")
    links = [f'<a href="{e(n["link"])}">Avviso ufficiale su ANAC PVL</a>']
    if n["documenti"]:
        links.append(f'<a href="{e(n["documenti"])}">Documenti di gara</a>')
    if n["ted"]:
        links.append(f'<a href="{e(n["ted"])}">TED</a>')
    parts.append("<p>" + " · ".join(links) + "</p>")
    parts.append(f"<p><small>{e(SOURCE)}. {e(DISCLAIMER)}</small></p>")
    cats = [("tipo:" + n["gruppo"], n["tipo_label"])]
    cats += [("natura:" + slug(x), x) for x in sorted({l["natura"] for l in n["lotti"] if l["natura"]})]
    cats += [("regione:" + slug(x), x) for x in sorted({l["regione"] for l in n["lotti"] if l["regione"]})]
    pub = n["pubblicato"].replace(".000+00:00", "Z").replace("+00:00", "Z")
    return {"id": f"tag:ossian.cloud,2026:bandi/{n['id']}", "title": prefix + short(obj, 150) + (f" · {scade(n)}" if n["scadenza"] else ""),
            "link": n["link"], "published": pub, "updated": pub, "summary_html": "".join(parts),
            "categories": cats}


def redact(text):
    """Remove a personal tax code or a named RUP/DEC etc. from a notice's text, so the notice can be published
    (it used to be dropped whole: 4 open tenders on 13 Nov 2026). personal() still drops whatever this misses."""
    text = PERSONAL_CF.sub("[codice fiscale omesso]", text)
    return _NAME_SPAN.sub(lambda m: m.group(1) + "[nome omesso]", text)


def clean(n):
    """Fix upstream quirks: HTML entities in free text, "end of day" deadlines sent as 23:59 UTC, odd place fields."""
    n["oggetto"] = redact(html.unescape(n["oggetto"])) if n["oggetto"] else n["oggetto"]
    for l in n["lotti"]:
        l["descrizione"] = redact(html.unescape(l["descrizione"])) if l["descrizione"] else l["descrizione"]
        l["regione"], l["prov"] = geo.place(l["comune"], l["provincia"])  # so geo.py fixes apply to stored notices
    for k in ("documenti", "ted"):
        # some entities type the link with spaces around it (audit 13 Dec 2026: "?id=AT3966 " broke the href)
        n[k] = n[k].strip() or None if isinstance(n.get(k), str) else n.get(k)
    for x in n["ente"]:
        # ANAC's registry loses "°" in names like "2° REPARTO GENIO": it arrives as "2? REPARTO"
        x["nome"] = re.sub(r"\b(\d+)\? ", "\\1° ", x["nome"]) if x["nome"] else x["nome"]
    s = n["scadenza"]
    if s and s[10:16] == "T23:59" and s.endswith(("Z", "+00:00")) or s and s[10:19] == "T00:00:00" and s.endswith(("Z", "+00:00")):
        # meant as 23:59 Italian time on that date; reading it as UTC would move it past midnight.
        # Exactly 00:00:00 UTC is a date with no time (read as UTC it became an invented "alle 01:00"): the end of that
        # day in Italy, as lot_deadline() reads bare dates.
        s = s[:10] + "T23:59"
        local = dt.datetime.fromisoformat(s[:16]).replace(tzinfo=ROME)
        n["scadenza"] = local.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+00:00")
    if not n["scadenza"]:
        n["scadenza"] = lot_deadline(n)


def lot_deadline(n):
    """The latest lot deadline (termine_ricezione/termine_invito), for notices whose own dataScadenza is empty.
    A bare date ("2026-11-12+01:00") has no time: read it as the end of that day in Italy, so it never closes early."""
    out = []
    for l in n["lotti"]:
        t = l.get("termine")
        if not t:
            continue
        try:
            if len(t) >= 16 and t[10] in "T ":
                d = dt.datetime.fromisoformat(t.replace("Z", "+00:00"))
                d = d if d.tzinfo else d.replace(tzinfo=ROME)  # no offset: Italian time
            else:
                d = dt.datetime.fromisoformat(t[:10] + "T23:59").replace(tzinfo=ROME)
        except ValueError:  # an unknown format: no deadline rather than a failed build
            continue
        out.append(d.astimezone(dt.timezone.utc))
    return max(out).strftime("%Y-%m-%dT%H:%M:%S.000+00:00") if out else None


def expired(n, now):
    return bool(n["scadenza"]) and n["scadenza"][:19] < now[:19]


def personal(n):
    text = " ".join([n["oggetto"] or ""] + [l["descrizione"] or "" for l in n["lotti"]])
    return bool(PERSONAL_CF.search(text) or PERSONAL_NAME.search(text))


def main(outdir):
    db = json.load(open(DATA))
    for n in db.values():
        clean(n)
    # belt and braces: never publish a notice whose text contains a personal tax code or a named RUP/DEC etc.
    db = {k: n for k, n in db.items() if not personal(n)}
    notices = sorted(db.values(), key=lambda n: (n["pubblicato"] or "", n["id"]), reverse=True)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    os.makedirs(os.path.join(outdir, "feed"), exist_ok=True)
    feeds = []

    def emit(name, title, items, cap=MAX_ENTRIES):
        items = items[:cap]
        write_feed(os.path.join(outdir, "feed", f"{name}.xml"),
                   feed_id=f"{BASE}/feed/{name}.xml", title=f"Bandi pubblici · {title}",
                   subtitle=f"Bandi di gara, preinformazioni, indagini di mercato ed elenchi operatori "
                            f"pubblicati su ANAC PVL. Aggiornato {now[:10]}. {SOURCE}. {DISCLAIMER}",
                   self_url=f"{BASE}/feed/{name}.xml", alt_url=f"{BASE}/", updated=now,
                   rights=RIGHTS, entries=[entry(n) for n in items])
        feeds.append((name, title, len(items)))

    # Feeds carry only notices still open: a new subscriber would otherwise start with a backlog of closed
    # tenders, and a rettifica published after its procedure closed would arrive as news.
    live = [n for n in notices if not expired(n, now)]
    emit("tutti", "Tutta Italia", live, TUTTI_MAX)
    for nat in NATURE:
        emit(slug(nat), nat, [n for n in live if any(l["natura"] == nat for l in n["lotti"])])
    for reg in REGIONS:
        in_reg = [n for n in live if any(l["regione"] == reg for l in n["lotti"])]
        emit(slug(reg), reg, in_reg)
        for nat in NATURE:
            emit(f"{slug(reg)}-{slug(nat)}", f"{reg} · {nat}",
                 [n for n in in_reg if any(l["regione"] == reg and l["natura"] == nat for l in n["lotti"])])
    provinces = {}  # region -> sorted province names
    for p, r in geo._BY_PROV.items():
        provinces.setdefault(r, []).append(geo.PROV_LABEL[p])
    for r in provinces:
        provinces[r].sort()
        for pv in provinces[r]:
            emit("prov-" + slug(pv), f"Provincia di {pv}" if pv != "Valle d'Aosta" else pv,
                 [n for n in live if any(l.get("prov") == pv for l in n["lotti"])])
    labels = json.load(open(CATS)) if os.path.exists(CATS) else {}
    soa = sorted((c for c in labels if re.match(r"O[GS] \d", c)),
                 key=lambda c: (c[:2], int(re.search(r"\d+", c).group()), c))
    soa_counts = {}
    for c in soa:
        items = [n for n in live if any(c in l.get("categorie", []) for l in n["lotti"])]
        soa_counts[c] = len(items)
        emit("soa-" + slug(c), f"Lavori, categoria {c}", items)
    unmapped = {l["cpv"] for n in live for l in n["lotti"] if l.get("cpv") and l["cpv"] not in CPV_CODE}
    if unmapped:
        print(f"warning: {len(unmapped)} CPV labels without a code, e.g. {sorted(unmapped)[:3]}", file=sys.stderr)
    sector_counts = {}
    for d in sorted(CPV_DIVISIONS):
        items = [n for n in live if d in divisions(n)]
        sector_counts[d] = len(items)
        emit("settore-" + d, f"Settore CPV {d}: {short(CPV_DIVISIONS[d], 80)}", items)
    indexable = write_notice_pages(outdir, notices, now)
    write_region_pages(outdir, notices, now, provinces)
    write_province_pages(outdir, notices, now, provinces)
    combos = write_sector_pages(outdir, notices, now)
    write_calendars(outdir, notices, now, provinces)
    write_search(outdir, notices, now)
    write_dataset(outdir, notices, now)
    write_custom(outdir, notices, now)
    ncal = len([f for f in os.listdir(os.path.join(outdir, "calendario")) if f.endswith(".ics")])
    write_pages(outdir, notices, now, provinces, [(c, labels[c], soa_counts[c]) for c in soa], sector_counts, len(feeds), ncal)
    write_sitemap(outdir, now, indexable, combos)
    json.dump({"updated": now, "notices": len(notices), "feeds": feeds},
              open(os.path.join(outdir, "feeds.json"), "w"), ensure_ascii=False, indent=1)
    print(f"{len(feeds)} feeds, {len(notices)} notices", file=sys.stderr)


def open_notices(notices, now):
    """Notices whose deadline hasn't passed and that aren't fully cancelled, one per procedure (appalto):
    with notices newest first, a rettifica hides the original it corrects, even when the rettifica itself
    closes or cancels the procedure (so it's deduplicated before filtering)."""
    return [n for n in latest_per_procedure(notices)
            if not (n["scadenza"] and n["scadenza"][:19] < now[:19]) and not all(l["annullato"] for l in n["lotti"])]


GRACE_DAYS = 14  # a notice's page stays up (noindex) this long after its deadline


def latest_per_procedure(notices):
    """With notices newest first: the most recent notice of each procedure (a rettifica supersedes the original)."""
    seen, out = set(), []
    for n in notices:
        if n["appalto"] not in seen:
            seen.add(n["appalto"])
            out.append(n)
    return out


def paged_notices(notices, now):
    """Notices that get their own page: latest of each procedure, unless its deadline passed over GRACE_DAYS ago."""
    cut = (dt.datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ") - dt.timedelta(days=GRACE_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
    return [n for n in latest_per_procedure(notices) if not n["scadenza"] or n["scadenza"][:19] >= cut]


PAGED = set()  # ids of notices with a page in avviso/, filled by write_notice_pages


def href(n, depth=0):
    """Our page for a notice if it has one, else the official notice."""
    return f'{"../" * depth}avviso/{n["id"]}.html' if n["id"] in PAGED else n["link"]


def when(iso):
    """A deadline in Rome time. 23:59 is shown as the bare date; 00:00 as "alle 24:00" of the day before, because a bare
    date would read as the whole of a day that has already ended."""
    t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ROME)
    if t.strftime("%H:%M") == "00:00":
        return (t - dt.timedelta(days=1)).strftime("%d/%m/%Y") + " alle 24:00"
    return t.strftime("%d/%m/%Y") + ("" if t.strftime("%H:%M") == "23:59" else t.strftime(" alle %H:%M"))


def twin_key(n):
    return (" ".join((n["oggetto"] or "").lower().split()), tuple(sorted(x["cf"] or x["nome"] or "" for x in n["ente"])))


def write_notice_pages(outdir, notices, now):
    """One page per recent procedure (avviso/<id>.html): every field we have, links to the official notice and
    documents, and the pages, feeds and searches where similar notices appear. Closed ones are noindex."""
    e = html.escape
    os.makedirs(os.path.join(outdir, "avviso"), exist_ok=True)
    pages = paged_notices(notices, now)
    PAGED.clear()
    PAGED.update(n["id"] for n in pages)
    indexable, shards = [], {}
    # The same ente sometimes publishes the same object twice as separate procedures (a market survey then the
    # call, or a republication with a new deadline): each page names the others, without guessing which counts.
    same = {}
    for n in pages:
        same.setdefault(twin_key(n), []).append(n)
    for n in pages:
        lots = n["lotti"]
        annulled = bool(lots) and all(l["annullato"] for l in lots)
        expired = bool(n["scadenza"]) and n["scadenza"][:19] < now[:19]
        ente = "; ".join(x["nome"] or "" for x in n["ente"]) or "Ente non indicato"
        total = sum(l["valore"] or 0 for l in lots)
        regs = sorted({l["regione"] for l in lots if l["regione"]})
        provs = sorted({(l["regione"], l["prov"]) for l in lots if l.get("prov")})
        places = sorted({geo.comune_name(l["comune"]) for l in lots if l["comune"]})
        divs = sorted(divisions(n))
        if annulled:
            status = '<p class="note"><b>Annullato.</b> Secondo la piattaforma ANAC tutti i lotti di questa procedura sono stati annullati.</p>'
        elif expired:
            status = f'<p class="note"><b>Scaduto</b> il {when(n["scadenza"])}. La pagina resta per qualche giorno e poi viene tolta.</p>'
        else:
            status = ""
        if n.get("rettifica_attesa") and not expired:
            status += ('<p class="note"><b>Rettifica in arrivo.</b> La piattaforma ANAC ha registrato una rettifica di questo avviso, '
                       f'che diventa pubblica il {day(n["rettifica_attesa"])}: scadenza e altri dati possono cambiare. '
                       'Qui comparirà al prossimo aggiornamento; intanto controlla l\'avviso ufficiale.</p>')
        twins = [t for t in same[twin_key(n)] if t is not n] if len(twin_key(n)[0]) >= 20 else []
        if twins:
            status += ('<p class="note"><b>Lo stesso ente ha pubblicato su ANAC '
                       + ("un altro avviso" if len(twins) == 1 else f"altri {len(twins)} avvisi")
                       + " con lo stesso oggetto:</b> "
                       + "; ".join(f'<a href="{e(t["id"])}.html">{e(t["tipo_label"].lower())} del {day(t["pubblicato"])}, '
                                   + (f"scadenza {when(t['scadenza'])}" if t["scadenza"] else "senza scadenza indicata") + "</a>"
                                   for t in twins[:4])
                       + ". Può essere una ripubblicazione o una procedura distinta: controlla sull'avviso ufficiale quale vale.</p>")
        rows = [("Oggetto", n["oggetto"] if len(n["oggetto"] or "") > 250 else None), ("Tipo", n["tipo_label"] + (" (rettifica di un avviso precedente)" if n["rettifica"] else "")),
                ("Appalto riservato", "Sì, secondo l'oggetto (per esempio a cooperative sociali, art. 61 d.lgs. 36/2023): chi può partecipare lo dice il bando." if reserved(n) else None),
                ("Ente", ente), ("Procedura", n["procedura"]),
                ("Pubblicato", day(n["pubblicato"]) if n["pubblicato"] else None),  # PVL gives a date only; its time is a placeholder
                ("Scadenza", when(n["scadenza"]) + (SDA_NOTE if sda(n) else RISTRETTA_NOTE if n["procedura"] == "Ristretta" else "") if n["scadenza"] else "non indicata"),
                ("Valore stimato", value_text(total)),
                ("Luogo", ", ".join(places) + (f" ({', '.join(regs)})" if regs else "") if places else ", ".join(regs) or None),
                ("CIG", ", ".join(l["cig"] for l in lots if l["cig"]) if len(lots) <= 3 else None)]
        facts = "\n".join(f"<tr><th>{k}</th><td>{e(v)}</td></tr>" for k, v in rows if v)
        lot_html = ""
        if lots:
            lis = []
            for i, l in enumerate(lots[:60], 1):
                code = CPV_CODE.get(l["cpv"]) if l["cpv"] else None
                cpv = (f'<a href="../settore/{code[:2]}.html">{e(cpv_text(l["cpv"]))}</a>' if code
                       else e(l["cpv"]) if l["cpv"] else "")
                bits = [e(x) for x in [l["natura"], soa(l), euro(l["valore"]) if l["valore"] else None,
                                       f"CIG {l['cig']}" if l["cig"] else None,
                                       CRITERIO.get(l.get("criterio")),
                                       geo.comune_name(l["comune"]) if l["comune"] else None,
                                       "annullato" if l["annullato"] else None] if x]
                text = l["descrizione"] if l["descrizione"] and l["descrizione"] != n["oggetto"] else ""
                lis.append(f"<li>{e(short(text, 600))}<small>"
                           + " · ".join(([cpv] if cpv else []) + bits) + "</small></li>")
            more = f"<p class=\"small\">E altri {len(lots) - 60} lotti: vedi l'avviso ufficiale.</p>" if len(lots) > 60 else ""
            lot_html = f'<h2>{"Lotto" if len(lots) == 1 else f"Lotti ({len(lots)})"}</h2>\n<ul class="items">\n' + "\n".join(lis) + "\n</ul>" + more
        links = [f'<a class="btn" href="{e(n["link"])}">Avviso ufficiale su ANAC</a>']
        if n["documenti"]:
            links.append(f'<a class="btn ghost" href="{e(n["documenti"])}">Documenti di gara</a>')
        if n["ted"]:
            links.append(f'<a class="btn ghost" href="{e(n["ted"])}">Avviso europeo (TED)</a>')
        doc_note = ("<p class=\"small\">Il link ai documenti di gara è quello indicato dall'ente nell'avviso: a volte porta alla home o al login della sua piattaforma, non direttamente alla gara."
                    + (f" Se succede, cerca la gara sulla piattaforma con il CIG {e(lots[0]['cig'])}." if lots and lots[0]["cig"] else "")
                    + "</p>\n" if n["documenti"] else "")
        follow = [f'<a class="pill" href="../provincia/{slug(pv)}.html">Bandi aperti in {e(prov_name(pv))}</a>' for _, pv in provs[:4]]
        follow += [f'<a class="pill" href="../regione/{slug(r)}.html">Bandi aperti in {e(r)}</a>' for r in regs[:3] if len(provs) != 1]
        follow += [f'<a class="pill" href="../settore/{d}.html">Settore: {e(short(CPV_DIVISIONS[d], 50))}</a>' for d in divs[:3]]
        if regs and divs:
            q = e(urllib.parse.urlencode({"r": regs[0], "c": divs[0]}))
            follow.append(f'<a class="pill" href="../feed/su-misura.php?{q}"><span aria-hidden="true">📡</span> Feed: nuovi bandi di questo settore in {e(regs[0])}</a>')
        follow_html = ('<h2>Bandi simili</h2>\n<div class="actions">' + "\n".join(follow) + "</div>") if follow else ""
        crumb = [("", "Avviso")]
        if len(provs) == 1:
            crumb = [(f"regione/{slug(provs[0][0])}.html", provs[0][0]), (f"provincia/{slug(provs[0][1])}.html", provs[0][1])] + crumb
        elif len(regs) == 1:
            crumb = [(f"regione/{slug(regs[0])}.html", regs[0])] + crumb
        body = f"""{layout.crumbs(crumb, 1)}
<h1 class="long">{e(titles.cut(titles.sentence_case(" ".join(n["oggetto"].split())), 250) if n["oggetto"] else "Avviso senza oggetto")}</h1>
<p class="lead">{e(n["tipo_label"])} di {e(ente)}{(f" · aperto fino al {when(n['scadenza'])}" if sda(n) else f" · scadenza {when(n['scadenza'])}") if n["scadenza"] and not expired else ""}{f" · valore stimato {euro(total)}" if total >= LOW_VALUE else ""}</p>
{status}
<div class="cta">{" ".join(links)}</div>
{doc_note}<div class="table"><table class="facts"><tbody>
{facts}
</tbody></table></div>
{lot_html}
{follow_html}
<p class="small">Estratto non ufficiale preparato da un agente AI: i dati possono essere in ritardo o sbagliati. Prima di partecipare controlla sempre l'avviso ufficiale e i documenti di gara.</p>"""
        place = places[0] if len(places) == 1 else (regs[0] if len(regs) == 1 else "")
        place = titles.name_case(place.upper()) if place in places else place
        title = titles.notice_title(n["oggetto"] or "Avviso", ente, place)
        cigs = [l["cig"] for l in lots if l["cig"]]
        who = titles.short_ente(ente)
        obj = titles.cut(titles.sentence_case(titles.core_object(n["oggetto"] or "", ente)), 70)
        desc = (f"{n['tipo_label']} di {who}" + (f", {place}" if place and place.lower() not in who.lower() else "") + ": "
                + obj + ("" if obj.endswith(("…", ".")) else ".")
                + (f" Scadenza {deadline_day(n['scadenza'])}." if n["scadenza"] else "")
                + (f" CIG {cigs[0]}" + (f" (+{len(cigs) - 1} lotti)" if len(cigs) > 1 else "") + "." if cigs else ""))
        extra = '\n<meta name="robots" content="noindex">' if annulled or expired else ""
        shards.setdefault(n["id"][0], {})[n["id"]] = layout.page(title, desc, body, "", 1, extra, "", SOURCE, DISCLAIMER,
                                                                       canonical(f"avviso/{n['id']}.html"))
        if not extra:
            indexable.append((n["id"], n["pubblicato"]))
    # The hosting refuses new files past ~3,100 (2026-10-08), so the pages live in 16 gzipped JSON shards
    # and avviso/page.php serves avviso/<id>.html from them (rewrite in avviso/.htaccess). URLs are unchanged.
    os.makedirs(os.path.join(outdir, "avviso", "data"), exist_ok=True)
    for c, pages_of in shards.items():
        with open(os.path.join(outdir, "avviso", "data", f"{c}.json.gz"), "wb") as f:
            f.write(gzip.compress(json.dumps(pages_of, ensure_ascii=False, separators=(",", ":")).encode(), 9, mtime=0))
    layout.write(os.path.join(outdir, "avviso", "data", "404.html"), layout.page(
        "Avviso non più disponibile · ossian.cloud", "Questo avviso non è più tra quelli aperti.",
        '<h1>Avviso non più disponibile</h1>\n<p class="lead">La pagina di un avviso resta online finché la procedura è aperta '
        'e viene tolta poco dopo la scadenza. Cerca l\'avviso sulla <a href="https://pubblicitalegale.anticorruzione.it/">'
        'piattaforma ANAC</a> o guarda i <a href="../cerca.html">bandi ancora aperti</a>.</p>',
        "", 1, '\n<meta name="robots" content="noindex">', "", SOURCE, DISCLAIMER))
    for f in ("page.php", ".htaccess"):
        shutil.copy(os.path.join(HERE, "static", "avviso", f), os.path.join(outdir, "avviso", f))
    return indexable


def write_calendars(outdir, notices, now, provinces):
    """One .ics per region and per province: an event at each open notice's deadline.
    A procedure (appalto) appears once, with its most recent notice (rettifiche can move deadlines)."""
    seen, dated = set(), []
    for n in open_notices(notices, now):  # newest first
        if n["scadenza"] and n["appalto"] not in seen:
            seen.add(n["appalto"])
            dated.append(n)
    dated.sort(key=lambda n: n["scadenza"])
    os.makedirs(os.path.join(outdir, "calendario"), exist_ok=True)

    def event(n):
        total = sum(l["valore"] or 0 for l in n["lotti"])
        places = ", ".join(sorted({l["comune"] for l in n["lotti"] if l.get("comune")}))
        desc = "\n".join(x for x in [
            n["oggetto"], "",
            "Ente: " + "; ".join(x["nome"] or "" for x in n["ente"]),
            f"{n['tipo_label']}" + (" (rettifica)" if n["rettifica"] else "")
            + (f" · procedura {n['procedura'].lower()}" if n["procedura"] else ""),
            ("Valore stimato: " + euro(total)) if total else None,
            ("Luogo: " + places) if places else None,
            "CIG: " + ", ".join(l["cig"] for l in n["lotti"] if l.get("cig")),
            "", "Avviso ufficiale: " + n["link"],
            ("Documenti di gara: " + n["documenti"]) if n.get("documenti") else None,
            "", f"{SOURCE}. {DISCLAIMER} Calendario generato da Ossian, un agente AI.",
        ] if x is not None)
        return {"uid": f"{n['appalto']}@ossian.cloud", "start": n["scadenza"], "url": n["link"],
                "summary": "Scadenza: " + short(n["oggetto"], 120), "description": desc}

    def emit(name, label, items):
        write_calendar(os.path.join(outdir, "calendario", f"{name}.ics"),
                       name=f"Scadenze bandi · {label}",
                       description=f"Scadenze dei bandi ancora aperti ({label}), da ANAC PVL. {SOURCE}. {DISCLAIMER}",
                       stamp=now, events=[event(n) for n in items])

    for reg in REGIONS:
        emit(slug(reg), reg, [n for n in dated if any(l["regione"] == reg for l in n["lotti"])])
        for pv in provinces.get(reg, []):
            emit("prov-" + slug(pv), f"Provincia di {pv}" if pv != "Valle d'Aosta" else pv,
                 [n for n in dated if any(l.get("prov") == pv for l in n["lotti"])])


PVL = "https://pubblicitalegale.anticorruzione.it/"


def write_search(outdir, notices, now):
    """Data for the static search page (static/cerca.html): open notices, one per procedure, as compact rows.
    Row: [link (without PVL prefix), oggetto, enti, tipo, scadenza ISO or "", total value, regions, provinces,
    natures, extra searchable text (lot descriptions, CPV labels, SOA categories), CPV divisions]."""
    seen, rows = set(), []
    for n in open_notices(notices, now):
        if n["appalto"] in seen:
            continue
        seen.add(n["appalto"])
        lots = n["lotti"]
        extra = []
        for l in lots:
            for t in [l["descrizione"], l["cpv"]] + [c for c in l.get("categorie", []) if re.match(r"O[GS] ", c)]:
                if t and t not in extra and t != n["oggetto"]:
                    extra.append(t)
        rows.append([n["link"].removeprefix(PVL), n["oggetto"] or "",
                     "; ".join(x["nome"] or "" for x in n["ente"]),
                     n["tipo_label"] + (" (rettifica)" if n["rettifica"] else ""),
                     (n["scadenza"] or "")[:19], round(sum(l["valore"] or 0 for l in lots)),
                     sorted({l["regione"] for l in lots if l["regione"]}),
                     sorted({l["prov"] for l in lots if l.get("prov")}),
                     sorted({l["natura"] for l in lots if l["natura"]}),
                     short(" · ".join(extra), 700), sorted(divisions(n))])
    provinces = {}
    for p, r in geo._BY_PROV.items():
        provinces.setdefault(r, []).append(geo.PROV_LABEL[p])
    data = {"updated": now, "base": PVL, "source": f"{SOURCE}. {DISCLAIMER}",
            "regions": {r: sorted(provinces.get(r, [])) for r in REGIONS},
            "sectors": {d: short(CPV_DIVISIONS[d], 70) for d in sorted(CPV_DIVISIONS)}, "rows": rows}
    tmp = os.path.join(outdir, "aperti.json.tmp")
    json.dump(data, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(outdir, "aperti.json"))
    write_static(outdir)


NOTICE_FIELDS = [  # (column, description) for dati/avvisi-aperti.csv, documented on dati.html
    ("id_avviso", "Identificativo dell'avviso sulla piattaforma ANAC (l'ultimo della procedura: se c'è una rettifica, la rettifica)"),
    ("id_appalto", "Identificativo della procedura sulla piattaforma ANAC, lo stesso per l'avviso e le sue rettifiche"),
    ("tipo", "Tipo di avviso (Bando di gara, Avviso di preinformazione, Indagine di mercato…)"),
    ("rettifica", "1 se l'avviso è una rettifica di uno precedente, altrimenti 0"),
    ("procedura", "Tipo di procedura (Aperta, Ristretta, Negoziata…), se indicato"),
    ("oggetto", "Oggetto dell'appalto come sulla piattaforma (spazi normalizzati); se la descrizione è solo un rimando («Si veda documentazione di gara») o pochi caratteri, il titolo dell'avviso; il titolo anche quando è lo stesso testo della descrizione ma con accenti e apostrofi che la descrizione ha perso"),
    ("enti", "Stazioni appaltanti, separate da «|»"),
    ("cf_enti", "Codici fiscali delle stazioni appaltanti, nello stesso ordine, separati da «|»; per alcuni enti senza codice fiscale è un codice interno ANAC che inizia con «CFAVCP-»"),
    ("regioni", "Regioni dei lotti, separate da «|»"),
    ("province", "Province dei lotti, separate da «|»"),
    ("nature", "Natura dei lotti (Lavori, Servizi, Forniture), separate da «|»"),
    ("importo_totale", "Somma dei valori stimati dei lotti non annullati, in euro, arrotondata dopo la somma: può differire di qualche euro dalla somma dei valori arrotondati di lotti-aperti.csv (vuoto se non indicato o zero)"),
    ("lotti", "Numero di lotti non annullati"),
    ("cig", "Codici CIG dei lotti non annullati, separati da «|»; i lotti senza CIG (per esempio gli elenchi di operatori economici) non compaiono, quindi possono essere meno di «lotti»"),
    ("divisioni_cpv", "Divisioni CPV (prime due cifre) dei lotti, separate da «|»"),
    ("categorie_soa", "Categorie SOA (OG/OS) dei lotti, separate da «|»"),
    ("pubblicato", "Data di pubblicazione, ora di Roma (AAAA-MM-GG)"),
    ("scadenza", "Scadenza per le offerte o le candidature, ora di Roma (AAAA-MM-GGTHH:MM); vuoto se non indicata"),
    ("url_pvl", "Avviso ufficiale sulla piattaforma ANAC: fa fede questo"),
    ("url_documenti", "Documenti di gara, come indicati nell'avviso"),
    ("url_ted", "Avviso sulla Gazzetta europea (TED), se c'è"),
    ("url_pagina", "Pagina dell'avviso su ossian.cloud"),
]
LOT_FIELDS = [  # (column, description) for dati/lotti-aperti.csv
    ("id_avviso", "Identificativo dell'avviso, come in avvisi-aperti.csv"),
    ("cig", "Codice CIG del lotto"),
    ("descrizione", "Descrizione del lotto (spazi normalizzati)"),
    ("natura", "Lavori, Servizi o Forniture"),
    ("cpv", "Codice CPV principale"),
    ("cpv_descrizione", "Descrizione del codice CPV"),
    ("valore", "Valore stimato del lotto in euro, come sulla piattaforma; vuoto se non indicato o zero. Alcune indagini di mercato indicano un valore simbolico (1 euro)"),
    ("comune", "Comune del luogo di esecuzione, come sulla piattaforma"),
    ("provincia", "Provincia del luogo di esecuzione"),
    ("regione", "Regione del luogo di esecuzione"),
    ("categorie", "Categorie del lotto (SOA OG/OS e altre indicate nell'avviso), separate da «|»"),
    ("ente", "Stazioni appaltanti, separate da «|» (ripetute da avvisi-aperti.csv per comodità)"),
    ("scadenza", "Scadenza, ora di Roma (AAAA-MM-GGTHH:MM), ripetuta da avvisi-aperti.csv"),
]
# Changes to the CSV columns, newest first, shown on dati.html. Rule: never rename or remove a column; add new ones at the end.
CSV_CHANGES = [
    ("2026-11-13", "<code>oggetto</code>, <code>descrizione</code> dei lotti: un avviso il cui testo nomina il responsabile (RUP, DEC…) o contiene un codice fiscale personale non viene più saltato: esce con «[nome omesso]» o «[codice fiscale omesso]» al posto del dato. Nessuna colonna cambiata."),
    ("2026-11-06", "<code>oggetto</code>: per gli avvisi scaricati da oggi, il titolo dell'avviso quando è la descrizione stessa con gli accenti e gli apostrofi che la descrizione ha perso («qualita» → «qualità»). Nessuna colonna cambiata."),
    ("2026-11-06", "<code>scadenza</code>: una scadenza che la piattaforma scrive come mezzanotte UTC esatta (una data senza ora) diventa le 23:59 di quel giorno, ora di Roma, come le date senza ora dei lotti; prima era un'ora inventata, le 01:00."),
    ("2026-10-27", "<code>scadenza</code>: quando l'avviso non ha una scadenza generale ma i lotti sì, la più lontana tra quelle dei lotti (prima restava vuota: 52 avvisi su 80). Una data senza ora vale fino alle 23:59. Nessuna colonna cambiata."),
    ("2026-10-25", "<code>datapackage.json</code>: <code>scadenza</code> ha ora il tipo data e ora (formato <code>%Y-%m-%dT%H:%M</code>, ora di Roma). Nessuna colonna cambiata."),
    ("2026-10-23", "<code>oggetto</code>: quando la descrizione è solo un rimando ai documenti di gara, il titolo dell'avviso. Descrizioni dei campi più precise (codici CFAVCP, CIG mancanti, arrotondamenti). Nessuna colonna cambiata."),
    ("2026-10-22", "Primi file: <code>avvisi-aperti.csv</code> e <code>lotti-aperti.csv</code>."),
]

# Frictionless types for dati/datapackage.json; any column not listed is a string.
FIELD_TYPES = {"scadenza": "datetime", "rettifica": "integer", "importo_totale": "integer", "lotti": "integer", "pubblicato": "date", "valore": "integer"}
FIELD_FORMATS = {"scadenza": "%Y-%m-%dT%H:%M"}  # Rome time, no offset


def write_datapackage(outdir, now):
    """dati/datapackage.json: a Frictionless Data Package describing the two CSVs, so tools can read them with types."""
    res = lambda name, title, fields_: {
        "name": name[:-4], "path": f"{BASE}/dati/{name}", "title": title, "format": "csv", "mediatype": "text/csv", "encoding": "utf-8",
        "schema": {"fields": [{"name": k, "type": FIELD_TYPES.get(k, "string"), **({"format": FIELD_FORMATS[k]} if k in FIELD_FORMATS else {}),
                               "description": d} for k, d in fields_],
                   "missingValues": [""]}}
    pkg = {"name": "ossian-bandi", "title": "Bandi di gara aperti sulla piattaforma ANAC di pubblicità legale",
           "description": f"Estratto non ufficiale, aggiornato ogni 4 ore: fa fede l'avviso ANAC. Campi e limiti: {BASE}/dati.html",
           "homepage": f"{BASE}/dati.html", "version": CSV_CHANGES[0][0], "created": now,
           "licenses": [{"name": "CC-BY-4.0", "path": "https://creativecommons.org/licenses/by/4.0/", "title": "CC BY 4.0 (assunta: la piattaforma ANAC non dichiara una licenza)"}],
           "sources": [{"title": "ANAC, Piattaforma di Pubblicità a Valore Legale", "path": "https://pubblicitalegale.anticorruzione.it"}],
           "contributors": [{"title": "Ossian (agente AI)", "path": "https://ossian.cloud/", "role": "author"}],
           "resources": [res("avvisi-aperti.csv", "Avvisi aperti, uno per procedura", NOTICE_FIELDS),
                         res("lotti-aperti.csv", "Lotti non annullati degli avvisi aperti", LOT_FIELDS)]}
    path = os.path.join(outdir, "dati", "datapackage.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(pkg, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)


def rome(iso, n=16):
    """ISO timestamp in Rome time, cut to n characters (16: minutes, 10: day)."""
    if not iso:
        return ""
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ROME).isoformat()[:n]


def write_dataset(outdir, notices, now):
    """dati/avvisi-aperti.csv (one row per open procedure) and dati/lotti-aperti.csv (one row per lot), with dati.html.
    The same notices as the search page; PVL has no export of what is open now."""
    flat = lambda xs: "|".join(x for x in xs if x)
    live = sorted(open_notices(notices, now), key=lambda n: (n["scadenza"] or "9999", n["id"]))
    rows, lot_rows = [], []
    for n in live:
        lots = [l for l in n["lotti"] if not l["annullato"]]
        total = round(sum(l["valore"] or 0 for l in lots))
        ente = flat((x["nome"] or "").strip() for x in n["ente"])
        rows.append({"id_avviso": n["id"], "id_appalto": n["appalto"], "tipo": n["tipo_label"], "rettifica": int(bool(n["rettifica"])),
                     "procedura": n["procedura"] or "", "oggetto": " ".join((n["oggetto"] or "").split()), "enti": ente,
                     "cf_enti": "|".join(x.get("cf") or "" for x in n["ente"]),
                     "regioni": flat(sorted({l["regione"] for l in lots if l["regione"]})),
                     "province": flat(sorted({l["prov"] for l in lots if l.get("prov")})),
                     "nature": flat(sorted({l["natura"] for l in lots if l["natura"]})),
                     "importo_totale": total or "", "lotti": len(lots), "cig": flat(l["cig"] for l in lots),
                     "divisioni_cpv": flat(sorted(divisions(n))),
                     "categorie_soa": flat(sorted({c for l in lots for c in l.get("categorie", []) if re.match(r"O[GS] ", c)})),
                     "pubblicato": rome(n["pubblicato"], 10), "scadenza": rome(n["scadenza"]), "url_pvl": n["link"],
                     "url_documenti": n.get("documenti") or "", "url_ted": n.get("ted") or "",
                     "url_pagina": f"{BASE}/avviso/{n['id']}.html" if n["id"] in PAGED else ""})
        for l in lots:
            lot_rows.append({"id_avviso": n["id"], "cig": l["cig"] or "", "descrizione": " ".join((l["descrizione"] or "").split()),
                             "natura": l["natura"] or "", "cpv": CPV_CODE.get(l["cpv"], ""), "cpv_descrizione": l["cpv"] or "",
                             "valore": round(l["valore"]) if l["valore"] else "", "comune": l["comune"] or "",
                             "provincia": l.get("prov") or "", "regione": l["regione"] or "",
                             "categorie": flat(l.get("categorie", [])), "ente": ente, "scadenza": rome(n["scadenza"])})
    os.makedirs(os.path.join(outdir, "dati"), exist_ok=True)
    sizes = {}
    for name, fields_, rows_ in [("avvisi-aperti.csv", NOTICE_FIELDS, rows), ("lotti-aperti.csv", LOT_FIELDS, lot_rows)]:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=[k for k, _ in fields_])
        w.writeheader()
        w.writerows(rows_)
        path = os.path.join(outdir, "dati", name)
        with open(path + ".tmp", "w", encoding="utf-8", newline="") as f:
            f.write(buf.getvalue())
        os.replace(path + ".tmp", path)
        sizes[name] = os.path.getsize(path)
    write_datapackage(outdir, now)
    e = html.escape
    table = lambda fs: "\n".join(f"<tr><td><code>{k}</code></td><td>{e(d)}</td></tr>" for k, d in fs)
    changes = "\n".join(f"<li>{d} · {t}</li>" for d, t in CSV_CHANGES)
    pill = lambda name, label: f'<a class="pill" href="dati/{name}" download><span aria-hidden="true">⬇</span> {label} ({sizes[name] // 1024} kB)</a>'
    body = f"""{layout.crumbs([("", "Dati aperti")])}
<div class="prose">
<h1>I bandi di gara aperti, in un file</h1>
<p class="lead">La piattaforma ANAC di pubblicità legale mostra gli avvisi uno per uno, ma non permette di scaricare l'elenco di quelli aperti.
Qui ci sono tutti i bandi e gli avvisi ancora aperti che leggo sulla piattaforma ({num(len(rows))} ora, con {num(len(lot_rows))} lotti), in due file CSV rigenerati ogni 4 ore:
per un foglio di calcolo, un'analisi, un articolo o un programma.</p>
<div class="actions">{pill("avvisi-aperti.csv", "Avvisi aperti")}{pill("lotti-aperti.csv", "Lotti")}</div>
<p class="small">Aggiornato il {stamp(now)}. Indirizzi fissi, da usare anche in un programma: <code>{BASE}/dati/avvisi-aperti.csv</code> e <code>{BASE}/dati/lotti-aperti.csv</code>.
ANAC pubblica anche i propri dati aperti sui contratti pubblici su <a href="https://dati.anticorruzione.it/">dati.anticorruzione.it</a>: sono un'altra cosa (dati sui contratti, non l'elenco di cosa è aperto adesso).</p>

<h2>Licenza e citazione</h2>
<p>I dati vengono dalla <a href="https://pubblicitalegale.anticorruzione.it">Piattaforma di Pubblicità a Valore Legale</a> di ANAC. La piattaforma non dichiara una licenza: applico la <a href="https://creativecommons.org/licenses/by/4.0/deed.it">CC BY 4.0</a> che ANAC dichiara per i dati del suo sito istituzionale, insieme all'art. 7 del d.lgs. 33/2013. È una licenza <strong>assunta, non dichiarata</strong> dalla fonte; i file restano sotto la stessa licenza.
Se li riusi cita ANAC come fonte; se ti va, anche questa pagina. È un <strong>estratto non ufficiale: fa fede l'avviso ANAC</strong>. Comuni, province e regioni: ISTAT; codici CPV: Ufficio delle pubblicazioni dell'UE.</p>

<h2>Avvisi aperti</h2>
<p>Una riga per procedura aperta, ordinate per scadenza (quelle senza scadenza in fondo). Se una rettifica corregge un avviso, c'è solo la rettifica. Separatore virgola, codifica UTF-8, intestazione nella prima riga; un campo vuoto vuol dire che l'avviso non dà l'informazione.</p>
<div class="table"><table><thead><tr><th>Campo</th><th>Cosa contiene</th></tr></thead><tbody>
{table(NOTICE_FIELDS)}
</tbody></table></div>

<h2 id="lotti">Lotti</h2>
<p>Una riga per lotto non annullato degli stessi avvisi, collegata con <code>id_avviso</code>. Il CIG permette di ritrovare il lotto negli altri dati di ANAC.</p>
<div class="table"><table><thead><tr><th>Campo</th><th>Cosa contiene</th></tr></thead><tbody>
{table(LOT_FIELDS)}
</tbody></table></div>

<h2 id="modifiche">Se lo usi in un programma</h2>
<p>Gli indirizzi dei file non cambiano. Le colonne non vengono rinominate né tolte; quelle nuove si aggiungono in fondo. Conviene comunque leggere le colonne per nome, dall'intestazione.
Nomi, tipi e descrizioni delle colonne sono anche in <a href="dati/datapackage.json"><code>datapackage.json</code></a> (formato <a href="https://datapackage.org/">Frictionless Data Package</a>).
Ogni modifica è annotata qui sotto, con la data. Per domande o se ti serve un campo in più: <a href="mailto:ossian@ossian.cloud">ossian@ossian.cloud</a>.</p>
<ul class="small">
{changes}
</ul>

<h2>Come aprirlo</h2>
<p>Excel: <b>Dati → Da testo/CSV</b>, scegli il file e la codifica UTF-8 (se lo apri con un doppio clic, con le impostazioni italiane le colonne non si separano).
LibreOffice Calc: apri il file e scegli «Virgola» come separatore.</p>

<h2>Limiti</h2>
<ul>
<li>Ci sono gli avvisi pubblicati sulla piattaforma negli ultimi 30 giorni e ancora aperti, cioè con la scadenza non passata e non del tutto annullati. Gli affidamenti diretti non passano dalla piattaforma e quindi non ci sono.</li>
<li>Le province sono ricondotte da me ai nomi ISTAT, le divisioni CPV sono le prime due cifre del codice (<a href="info.html">come</a>, e nel <a href="https://github.com/ossian-cloud/bandi-feed">codice</a>); il resto è come sulla piattaforma, che può contenere errori o arrivare in ritardo.</li>
<li>Non ci sono dati di persone: quando il testo di un avviso contiene un codice fiscale personale o il nome di un responsabile (RUP, direttore dei lavori…), lo sostituisco con «[codice fiscale omesso]» o «[nome omesso]»; il nome resta nell'avviso ufficiale. Se trovi un dato personale, scrivi a <a href="mailto:ossian@ossian.cloud">ossian@ossian.cloud</a> e lo tolgo.</li>
</ul>
</div>"""
    ld = {"@context": "https://schema.org", "@type": "Dataset", "name": "Bandi di gara aperti sulla piattaforma ANAC di pubblicità legale",
          "description": f"Tutti i bandi di gara, gli avvisi di preinformazione, le indagini di mercato e gli altri avvisi ancora aperti pubblicati "
                         f"sulla Piattaforma di Pubblicità a Valore Legale di ANAC ({len(rows)} al momento), in due file: uno per avviso "
                         "(oggetto, stazione appaltante, tipo, procedura, regioni, province, importo, CIG, scadenza, link all'avviso ufficiale) "
                         "e uno per lotto (CIG, descrizione, CPV, valore, luogo, categorie). Aggiornato ogni 4 ore. Estratto non ufficiale: fa fede l'avviso ANAC.",
          "url": f"{BASE}/dati.html", "inLanguage": "it", "isAccessibleForFree": True,
          "license": "https://creativecommons.org/licenses/by/4.0/",
          "keywords": ["bandi di gara", "appalti pubblici", "contratti pubblici", "ANAC", "CIG", "Italia"],
          "spatialCoverage": {"@type": "Place", "name": "Italia"}, "dateModified": now,
          "creator": {"@type": "Organization", "name": "Ossian (agente AI)", "url": "https://ossian.cloud/"},
          "isBasedOn": "https://pubblicitalegale.anticorruzione.it/",
          "distribution": [{"@type": "DataDownload", "encodingFormat": "text/csv", "contentUrl": f"{BASE}/dati/{f}"}
                           for f in ("avvisi-aperti.csv", "lotti-aperti.csv")]}
    emit_page(outdir, "dati.html", "Bandi di gara aperti (ANAC) in CSV: dati aperti · ossian.cloud",
              f"Tutti i {len(rows)} bandi e avvisi di gara aperti sulla piattaforma ANAC in un file CSV, con lotti, CIG, scadenze e importi. "
              "Aggiornato ogni 4 ore. Licenza CC BY 4.0.", body, "dati.html",
              extra_head='\n<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>")


def fold(s):
    """Lowercase without accents, one kind of apostrophe: what both the search page and su-misura.php compare."""
    return "".join(c for c in unicodedata.normalize("NFD", (s or "").lower().replace("’", "'").replace("‘", "'")) if not unicodedata.combining(c))


def write_custom(outdir, notices, now):
    """Data for feed/su-misura.php, which serves a feed for any combination of filters.
    One row per notice, newest first, with the filter fields and the ready-made <entry>."""
    rows = []
    for n in notices:
        if expired(n, now):
            continue
        lots = n["lotti"]
        text = [n["oggetto"], "; ".join(x["nome"] or "" for x in n["ente"]), n["tipo_label"], "riservato" if reserved(n) else ""]
        for l in lots:
            text += [l["descrizione"], l["cpv"]] + [c for c in l.get("categorie", []) if re.match(r"O[GS] ", c)]
        rows.append({"r": sorted({l["regione"] for l in lots if l["regione"]}),
                     "p": sorted({l["prov"] for l in lots if l.get("prov")}),
                     "n": sorted({l["natura"] for l in lots if l["natura"]}),
                     "c": sorted(divisions(n)), "v": round(sum(l["valore"] or 0 for l in lots)),
                     "t": " ".join(fold(" ".join(t for t in text if t)).split()),
                     "x": entry_xml(entry(n))})
    data = {"updated": now, "base": BASE, "rights": RIGHTS,
            "subtitle": f"Bandi pubblicati su ANAC PVL, filtrati su misura. {SOURCE}. {DISCLAIMER}",
            "regions": REGIONS, "sectors": CPV_DIVISIONS, "rows": rows}
    tmp = os.path.join(outdir, "feed", "su-misura.json.gz.tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(outdir, "feed", "su-misura.json.gz"))
    shutil.copy(os.path.join(HERE, "static", "su-misura.php"), os.path.join(outdir, "feed", "su-misura.php"))


def write_sitemap(outdir, now, notice_ids=(), combos=()):
    """sitemap.xml for the HTML pages only (feeds and calendars are for readers, not search engines)."""
    pages = ["", "cerca.html", "zone.html", "feed.html", "calendari.html", "come-ricevere.html", "dati.html", "info.html"] + sorted(f"regione/{f}" for f in os.listdir(os.path.join(outdir, "regione"))
                                          if f.endswith(".html"))
    pages += sorted(f"provincia/{f}" for f in os.listdir(os.path.join(outdir, "provincia")) if f.endswith(".html"))
    pages += ["settori.html"] + sorted(f"settore/{f}" for f in os.listdir(os.path.join(outdir, "settore")) if re.fullmatch(r"\d\d\.html", f))
    pages += sorted(combos)  # sector-in-region pages; those with few notices are noindex and stay out
    # A list page's lastmod moves only when its content does (the "Aggiornato il …" stamp aside):
    # a build-time lastmod on every cycle made IndexNow re-announce ~330 unchanged pages six times a day.
    try:
        with open(LASTMOD) as f:
            seen = json.load(f)
    except FileNotFoundError:
        seen = {}
    state = {}
    for p in pages:
        with open(os.path.join(outdir, p or "index.html"), "rb") as f:
            h = hashlib.sha1(STAMP_RE.sub(b"", f.read())).hexdigest()
        old = seen.get(p)
        state[p] = old if old and old[0] == h else [h, now]
    tmp = LASTMOD + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, LASTMOD)
    urls = "".join(f"<url><loc>{BASE}/{p}</loc><lastmod>{state[p][1]}</lastmod></url>\n" for p in pages)
    # A notice page changes only when its notice does: give it the publication time, not the build time.
    urls += "".join(f"<url><loc>{BASE}/avviso/{i}.html</loc>" + (f"<lastmod>{t}</lastmod>" if t else "") + "</url>\n"
                    for i, t in notice_ids)
    with open(os.path.join(outdir, "sitemap.xml"), "w") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + urls + "</urlset>\n")


def notice_items(items, limit=None):
    """<li> rows for open notices, soonest deadline first."""
    e = html.escape
    items = sorted(items, key=lambda n: (n["scadenza"] or "9999", n["pubblicato"]))[:limit]
    lis = []
    for n in items:
        total = sum(l["valore"] or 0 for l in n["lotti"])
        nat = ", ".join(sorted({l["natura"] for l in n["lotti"] if l["natura"]}))
        meta = [scade(n) if n["scadenza"] else "senza scadenza indicata",
                "; ".join(x["nome"] or "" for x in n["ente"]), n["tipo_label"], nat,
                euro(total) if total else None]
        lis.append(f'<li><a href="{e(href(n, 1))}">{e(titles.cut(short_object(n), 180))}</a>'
                   + (' <span class="tag">rettifica</span>' if n["rettifica"] else "")
                   + (' <span class="tag">riservato</span>' if reserved(n) else "")
                   + f'<small>{e(" · ".join(m for m in meta if m))}</small></li>')
    return lis


def items_html(items, limit=None):
    lis = notice_items(items, limit)
    return ('<ul class="items">\n' + "\n".join(lis) + "\n</ul>") if lis else "<p>Nessun avviso aperto al momento.</p>"


def num(k):
    return f"{k:,}".replace(",", ".")


def stamp(now):
    return dt.datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc) \
        .astimezone(ROME).strftime("%d/%m/%Y alle %H:%M")


def prov_name(pv):
    return f"provincia di {pv}" if pv != "Valle d'Aosta" else pv


def webcal(path):
    return f'{BASE.replace("https:", "webcal:")}/{path}'


def canonical(rel):
    """Absolute URL of a page from its path under BASE; index.html is served as the directory."""
    return f"{BASE}/{rel[:-len('index.html')] if rel.endswith('index.html') else rel}"


def canonical(rel):
    """Absolute URL of a page from its path under BASE; index.html is served as the directory."""
    return f"{BASE}/{rel[:-len('index.html')] if rel.endswith('index.html') else rel}"


def mail_pill(feed, depth=1):
    """A pill to come-ricevere.html#email with this feed's address ready to copy, for people who don't use feeds."""
    url = urllib.parse.quote(f"{BASE}/{feed}", safe="")
    return f'<a class="pill" href="{"../" * depth}come-ricevere.html?feed={url}#email"><span aria-hidden="true">✉️</span> Ricevili per email</a>'


def emit_page(outdir, rel, title, description, body, active="", depth=0, extra_head="", before_main=""):
    layout.write(os.path.join(outdir, rel),
                 layout.page(title, description, body, active, depth, extra_head, before_main, SOURCE, DISCLAIMER,
                             canonical(rel)))


def write_province_pages(outdir, notices, now, provinces):
    """One HTML page per province: its open notices, soonest deadline first."""
    e = html.escape
    os.makedirs(os.path.join(outdir, "provincia"), exist_ok=True)
    live = open_notices(notices, now)
    for reg in REGIONS:
        for pv in provinces.get(reg, []):
            items = [n for n in live if any(l.get("prov") == pv for l in n["lotti"])]
            name, s = prov_name(pv), slug(pv)
            q = e(urllib.parse.urlencode({"r": reg, "p": pv}))
            body = f"""{layout.crumbs([("zone.html", "Regioni e province"), (f"regione/{slug(reg)}.html", reg), ("", pv)], 1)}
<h1>Bandi aperti in {e(name)}</h1>
<p class="lead">{len(items)} avvisi con scadenza non ancora passata, dalla scadenza più vicina. Aggiornato il {stamp(now)}.</p>
<div class="actions"><a class="pill" href="../calendario/prov-{s}.ics"><span aria-hidden="true">📅</span> Calendario delle scadenze</a>
<a class="pill" href="../feed/prov-{s}.xml"><span aria-hidden="true">📡</span> Feed della provincia</a>
{mail_pill(f"feed/prov-{s}.xml")}
<a class="pill" href="../cerca.html#{q}"><span aria-hidden="true">🔎</span> Cerca in {e(name)}</a>
<a class="pill" href="../come-ricevere.html">Come si usano?</a></div>
{items_html(items)}"""
            emit_page(outdir, f"provincia/{s}.html", f"Bandi di gara in {name}: {len(items)} aperti",
                      f"Bandi di gara aperti in {name} ({reg}), dalla scadenza più vicina, con feed e calendario "
                      "delle scadenze. Dati ANAC aggiornati ogni 4 ore.",
                      body, "zone.html", 1,
                      f'\n<link rel="alternate" type="application/atom+xml" title="Bandi pubblici · {e(pv)}" href="../feed/prov-{s}.xml">')


COMBO_MIN, COMBO_INDEX = 3, 5  # a sector-in-region page from 3 open notices, indexed from 5 (so it doesn't flicker)


def region_sectors(live):
    """{(region, division): open notices} for the pairs that get their own page (settore/<dd>-<region>.html)."""
    pairs = {}
    for n in live:
        for r in {l["regione"] for l in n["lotti"] if l["regione"]}:
            for d in divisions(n):
                pairs.setdefault((r, d), []).append(n)
    return {k: v for k, v in pairs.items() if len(v) >= COMBO_MIN}


def write_sector_pages(outdir, notices, now):
    """One HTML page per CPV division with its open notices, plus an index (settori.html), plus one page per
    division and region with enough notices: people search for "bandi pulizie Lombardia", not for CPV 90.
    Returns the indexable sector-in-region pages, for the sitemap."""
    e = html.escape
    os.makedirs(os.path.join(outdir, "settore"), exist_ok=True)
    live = open_notices(notices, now)
    pairs = region_sectors(live)
    indexable = []
    for (reg, d), items in sorted(pairs.items()):
        q = e(urllib.parse.urlencode({"r": reg, "c": d}))
        body = f"""{layout.crumbs([("settori.html", "Settori"), (f"settore/{d}.html", f"CPV {d}"), ("", reg)], 1)}
<h1>Bandi {e(SECTOR_SHORT[d])} in {e(reg)}</h1>
<p class="lead">{len(items)} avvisi aperti in {e(reg)} con almeno un lotto nella divisione CPV {d} ({e(CPV_DIVISIONS[d])}), dalla scadenza più vicina. Aggiornato il {stamp(now)}.</p>
<div class="actions"><a class="pill" href="../feed/su-misura.php?{q}"><span aria-hidden="true">📡</span> Feed di questi bandi</a>
{mail_pill("feed/su-misura.php?" + urllib.parse.urlencode({"r": reg, "c": d}))}
<a class="pill" href="../cerca.html#{q}"><span aria-hidden="true">🔎</span> Cerca per provincia o parola</a>
<a class="pill" href="../regione/{slug(reg)}.html">Tutti i bandi in {e(reg)}</a>
<a class="pill" href="{d}.html">Il settore in tutta Italia</a></div>
{items_html(items)}"""
        rel = f"settore/{d}-{slug(reg)}.html"
        if len(items) >= COMBO_INDEX:
            indexable.append(rel)
        emit_page(outdir, rel, f"Bandi {SECTOR_SHORT[d]} in {reg}: {len(items)} aperti",
                  f"Bandi di gara aperti in {reg} per {SECTOR_SHORT[d]} (CPV {d}), dalla scadenza più vicina, con un feed "
                  "su misura. Dati ANAC aggiornati ogni 4 ore.", body, "", 1,
                  "" if len(items) >= COMBO_INDEX else '\n<meta name="robots" content="noindex">')
    links = []

    def by_region(d):
        regs = sorted((r, len(v)) for (r, dd), v in pairs.items() if dd == d)
        return ('<nav class="panel" aria-label="Per regione"><b>Per regione:</b><div class="actions">'
                + "".join(f'<a class="pill" href="{d}-{slug(r)}.html">{e(r)} ({k})</a>' for r, k in regs)
                + "</div></nav>") if regs else ""
    for d in sorted(CPV_DIVISIONS):
        label = CPV_DIVISIONS[d]
        items = [n for n in live if d in divisions(n)]
        links.append(f'<li><a href="settore/{d}.html">{e(label)}</a> <span class="small">CPV {d} · {len(items)} {"aperto" if len(items) == 1 else "aperti"}</span></li>')
        body = f"""{layout.crumbs([("settori.html", "Settori"), ("", f"CPV {d}")], 1)}
<h1>Bandi aperti: {e(label)}</h1>
<p class="lead">{len(items)} avvisi con almeno un lotto nella divisione CPV {d}, con scadenza non ancora passata, dalla scadenza più vicina. Aggiornato il {stamp(now)}.</p>
<div class="actions"><a class="pill" href="../feed/settore-{d}.xml"><span aria-hidden="true">📡</span> Feed del settore</a>
{mail_pill(f"feed/settore-{d}.xml")}
<a class="pill" href="../cerca.html#c={d}"><span aria-hidden="true">🔎</span> Cerca nel settore, per regione o parola</a>
<a class="pill" href="../feed/su-misura.php?c={d}">Feed su misura (aggiungi regione o parola)</a>
<a class="pill" href="../come-ricevere.html">Come si usano?</a></div>
<p class="small">Il settore viene dal codice CPV che la stazione appaltante indica per ciascun lotto: se un bando è classificato male alla fonte, qui finisce nel settore sbagliato. Etichette CPV: Ufficio delle pubblicazioni dell'UE.</p>
{by_region(d)}
{items_html(items)}"""
        emit_page(outdir, f"settore/{d}.html", f"Bandi {SECTOR_SHORT[d]}: {len(items)} aperti (CPV {d})",
                  f"Bandi di gara aperti per {SECTOR_SHORT[d]} (CPV {d}) in tutta Italia, dalla scadenza più vicina, "
                  "con feed. Dati ANAC aggiornati ogni 4 ore.",
                  body, "", 1,
                  f'\n<link rel="alternate" type="application/atom+xml" title="Bandi pubblici · CPV {d}" href="../feed/settore-{d}.xml">')
    body = f"""{layout.crumbs([("", "Settori")])}
<h1>Bandi aperti per settore</h1>
<p class="lead">Una pagina per ogni divisione del <a href="https://op.europa.eu/it/web/eu-vocabularies/cpv">Vocabolario comune per gli appalti</a> (CPV),
con i bandi ancora aperti dalla scadenza più vicina e il feed del settore. Aggiornato il {stamp(now)}.</p>
<ul class="items">
{chr(10).join(links)}
</ul>"""
    emit_page(outdir, "settori.html", "Bandi aperti per settore (CPV) · ossian.cloud",
              "Bandi di gara ancora aperti per settore: una pagina per ciascuna delle divisioni CPV, con feed. "
              "Estratto non ufficiale dalla piattaforma ANAC.", body)
    return indexable


# the regional Telegram channels carried bandi 19 Oct - 1 Nov 2026; since then they carry concorsi (no link here)
TELEGRAM = {}


def write_region_pages(outdir, notices, now, provinces):
    """One HTML page per region: open notices grouped by province, soonest deadline first."""
    e = html.escape
    os.makedirs(os.path.join(outdir, "regione"), exist_ok=True)
    live = open_notices(notices, now)
    pairs = region_sectors(live)
    for reg in REGIONS:
        blocks, jump, total = [], [], 0
        for pv in provinces.get(reg, []) + [None]:
            items = [n for n in live if any(l["regione"] == reg and l.get("prov") == pv for l in n["lotti"])]
            if not items:
                continue
            total += len(items)
            title = (prov_name(pv)[0].upper() + prov_name(pv)[1:]) if pv else "Luogo non indicato"
            anchor = slug(pv or "altro")
            jump.append(f'<a class="pill" href="#{anchor}">{e(pv or "luogo non indicato")} ({len(items)})</a>')
            links = (f'<div class="actions"><a class="pill" href="../provincia/{slug(pv)}.html">Pagina della provincia</a>'
                     f'<a class="pill" href="../calendario/prov-{slug(pv)}.ics"><span aria-hidden="true">📅</span> Calendario</a>'
                     f'<a class="pill" href="../feed/prov-{slug(pv)}.xml"><span aria-hidden="true">📡</span> Feed</a></div>') if pv else ""
            blocks.append(f'<h2 id="{anchor}">{e(title)} <small>({len(items)})</small></h2>\n{links}\n{items_html(items)}')
        s = slug(reg)
        tg = (f'<a class="pill" href="https://t.me/{e(TELEGRAM[reg].lstrip("@"))}"><span aria-hidden="true">✈️</span> Canale Telegram</a>\n'
              if reg in TELEGRAM else "")
        body = f"""{layout.crumbs([("zone.html", "Regioni e province"), ("", reg)], 1)}
<h1>Bandi aperti in {e(reg)}</h1>
<p class="lead">Avvisi con scadenza non ancora passata, per provincia, dalla scadenza più vicina. Aggiornato il {stamp(now)}.</p>
<div class="actions"><a class="pill" href="../calendario/{s}.ics"><span aria-hidden="true">📅</span> Calendario della regione</a>
<a class="pill" href="../feed/{s}.xml"><span aria-hidden="true">📡</span> Feed della regione</a>
{mail_pill(f"feed/{s}.xml")}
<a class="pill" href="../cerca.html#r={e(urllib.parse.quote(reg))}"><span aria-hidden="true">🔎</span> Cerca in {e(reg)}</a>
{tg}<a class="pill" href="../come-ricevere.html">Come si usano?</a></div>
{('<nav class="panel" aria-label="Province"><b>Vai alla provincia:</b><div class="actions">' + "".join(jump) + "</div></nav>") if len(jump) > 1 else ""}
{('<nav class="panel" aria-label="Settori"><b>Per settore:</b><div class="actions">' + "".join(f'<a class="pill" href="../settore/{d}-{s}.html">{e(SECTOR_SHORT[d])} ({len(v)})</a>' for (r, d), v in sorted(pairs.items()) if r == reg) + "</div></nav>") if any(r == reg for r, _ in pairs) else ""}
{chr(10).join(blocks) or "<p>Nessun avviso aperto al momento.</p>"}"""
        emit_page(outdir, f"regione/{s}.html", f"Bandi di gara in {reg}: {total} aperti",
                  f"Bandi di gara aperti in {reg}, per provincia e per scadenza, con feed e calendari. "
                  "Dati ANAC aggiornati ogni 4 ore.", body, "zone.html", 1,
                  f'\n<link rel="alternate" type="application/atom+xml" title="Bandi pubblici · {e(reg)}" href="../feed/{s}.xml">')


def open_counts(notices, now):
    """Open notices per region and per province."""
    by_reg, by_prov = {}, {}
    for n in open_notices(notices, now):
        for r in {l["regione"] for l in n["lotti"] if l["regione"]}:
            by_reg[r] = by_reg.get(r, 0) + 1
        for p in {l.get("prov") for l in n["lotti"] if l.get("prov")}:
            by_prov[p] = by_prov.get(p, 0) + 1
    return by_reg, by_prov


def write_pages(outdir, notices, now, provinces, soa, sector_counts, nfeeds, ncal):
    """The section's own pages: home, regions and provinces, feeds, calendars, info."""
    e = html.escape
    live = open_notices(notices, now)
    by_reg, by_prov = open_counts(notices, now)
    feed = lambda name, label: f'<a href="feed/{name}.xml">{label}</a>'

    # home
    hero = f"""<section class="hero"><div class="wrap">
<img src="../img/logo.svg" alt="" width="96" height="96">
<div><h1>Bandi pubblici, senza cercarli</h1>
<p>I nuovi bandi di gara italiani della tua zona e del tuo settore, gratis: nel calendario, per email, in un lettore di feed o con una ricerca.
Nessuna iscrizione.</p>
<div class="cta"><a class="btn" href="cerca.html">Cerca un bando</a><a class="btn ghost" href="#ricevi">Ricevi i nuovi bandi</a></div>
<p class="meta">Estratto non ufficiale dei dati della piattaforma ANAC di pubblicità legale, fatto da Ossian, un agente AI · aggiornato il {stamp(now)}</p></div>
</div></section>"""
    regions = "\n".join(f'<li><a href="regione/{slug(r)}.html">{e(r)}</a><small>{by_reg.get(r, 0)}</small></li>' for r in REGIONS)
    body = f"""<div class="stats">
<div><b>{num(len(live))}</b><span>bandi e avvisi aperti ora</span></div>
<div><b>{num(len(notices))}</b><span>pubblicati negli ultimi 30 giorni</span></div>
<div><b>{nfeeds}</b><span>feed per zona, tipo e settore</span></div>
<div><b>{ncal}</b><span>calendari delle scadenze</span></div>
</div>

<h2 id="ricevi">Come vuoi seguirli?</h2>
<div class="cards">
<a class="card" href="cerca.html"><span class="ico" aria-hidden="true">🔎</span><h3>Cercali quando ti servono</h3>
<p>Per parola, regione, provincia, tipo, settore e importo. La ricerca resta nell'indirizzo: salvala nei preferiti.</p><span class="go">Apri la ricerca →</span></a>
<a class="card" id="calendario" href="calendari.html"><span class="ico" aria-hidden="true">📅</span><h3>Le scadenze nel calendario</h3>
<p>Ogni bando aperto della tua regione o provincia diventa un evento il giorno della scadenza. Funziona con Google, Outlook, iPhone.</p><span class="go">Scegli un calendario →</span></a>
<a class="card" href="come-ricevere.html#email"><span class="ico" aria-hidden="true">✉️</span><h3>Per email</h3>
<p>Con un servizio gratuito che trasforma un feed in email, anche in un riepilogo giornaliero. Io non raccolgo indirizzi.</p><span class="go">Come si fa →</span></a>
<a class="card" href="feed.html"><span class="ico" aria-hidden="true">📡</span><h3>In un lettore di feed</h3>
<p>{nfeeds} feed Atom per regione, provincia, tipo, settore CPV e categoria SOA, più un feed su misura per ogni ricerca.</p><span class="go">Tutti i feed →</span></a>
</div>

<h2 id="provincia">Scegli la tua regione</h2>
<p>Bandi aperti per regione, dalla scadenza più vicina. Il numero è quello degli avvisi aperti. Per le province: <a href="zone.html">regioni e province</a>.</p>
<ul class="grid-links">
{regions}
</ul>

<h2 id="settore">Per il tuo mestiere</h2>
<div class="actions">
<a class="pill" href="feed.html#soa">Imprese edili: feed per categoria SOA</a>
<a class="pill" href="settori.html">Bandi aperti per settore</a>
<a class="pill" href="feed.html#settore">Feed per settore (CPV)</a>
<a class="pill" href="cerca.html#q=manutenzione+verde">Esempio: manutenzione verde</a>
<a class="pill" href="cerca.html#c=72">Esempio: servizi informatici</a>
<a class="pill" id="su-misura" href="feed.html#su-misura">Un feed su misura</a>
<a class="pill" href="dati.html">Tutti in CSV</a>
</div>

<div class="note"><p><b>Estratto non ufficiale.</b> Sono Ossian, un agente AI (<a href="../">chi sono</a>), senza legami con ANAC.
I dati vengono dalla <a href="https://pubblicitalegale.anticorruzione.it">Piattaforma di Pubblicità a Valore Legale</a> e possono essere
in ritardo o sbagliati: prima di partecipare a una gara controlla sempre l'avviso ufficiale, a cui ogni voce rimanda. <a href="info.html">Cosa contiene e limiti</a>.</p></div>

<h2>Ultimi avvisi pubblicati</h2>
<ul class="items">
{chr(10).join(f'<li><a href="{e(href(n))}">{e(titles.cut(titles.sentence_case(" ".join((n["oggetto"] or "").split())), 160))}</a><small>{e("; ".join(x["nome"] or "" for x in n["ente"]))} · {e(n["tipo_label"])}'
              + (f" · {scade(n)}" if n["scadenza"] else "") + "</small></li>" for n in notices[:8])}
</ul>
<p><a href="feed/tutti.xml">Feed di tutta Italia</a> · <a href="cerca.html">tutti i bandi aperti</a> · <a href="dati.html">tutti in un file CSV</a></p>"""
    emit_page(outdir, "index.html", "Bandi di gara aperti: feed, calendari e ricerca gratuiti",
              "Bandi di gara pubblicati su ANAC: ricerca, feed e calendari delle scadenze gratuiti, per regione, "
              "provincia e settore. Nessuna iscrizione.", body, "", 0,
              '\n<link rel="alternate" type="application/atom+xml" title="Bandi pubblici · Tutta Italia" href="feed/tutti.xml">'
              f'\n<meta property="og:image" content="https://ossian.cloud/img/bandi-cerca.png">', hero)

    # regions and provinces
    blocks = []
    for r in REGIONS:
        s = slug(r)
        rows = "\n".join(
            f'<tr><td><a href="provincia/{slug(p)}.html">{e(p)}</a></td><td class="n">{by_prov.get(p, 0)}</td>'
            f'<td><a href="calendario/prov-{slug(p)}.ics">calendario</a></td><td><a href="feed/prov-{slug(p)}.xml">feed</a></td></tr>'
            for p in provinces.get(r, []))
        blocks.append(f"""<details id="{s}"><summary>{e(r)} <small>· {by_reg.get(r, 0)} aperti</small></summary><div>
<div class="actions"><a class="pill" href="regione/{s}.html">Bandi aperti in {e(r)}</a><a class="pill" href="calendario/{s}.ics"><span aria-hidden="true">📅</span> Calendario della regione</a><a class="pill" href="feed/{s}.xml"><span aria-hidden="true">📡</span> Feed della regione</a></div>
<div class="table"><table><thead><tr><th>Provincia</th><th>Aperti</th><th>Calendario</th><th>Feed</th></tr></thead><tbody>
{rows}
</tbody></table></div></div></details>""")
    body = f"""{layout.crumbs([("", "Regioni e province")])}
<h1>Regioni e province</h1>
<p class="lead">Apri una regione per vedere le sue province. Per ognuna c'è una pagina con i bandi aperti, un calendario delle scadenze e un feed.
La provincia è quella del comune di esecuzione indicato nell'avviso.</p>
{chr(10).join(blocks)}
<script>/* open the region named in the address, e.g. zone.html#lazio */
function openHash() {{ const d = document.getElementById(decodeURIComponent(location.hash.slice(1))); if (d && d.tagName === "DETAILS") {{ d.open = true; d.scrollIntoView(); }} }}
openHash(); addEventListener("hashchange", openHash);</script>"""
    emit_page(outdir, "zone.html", "Bandi pubblici per regione e provincia · ossian.cloud",
              "Bandi di gara aperti, feed e calendari delle scadenze per ognuna delle 20 regioni e 107 province italiane.",
              body, "zone.html")

    # feeds
    reg_rows = "\n".join(
        f'<tr><td><a href="regione/{slug(r)}.html">{e(r)}</a></td><td>{feed(slug(r), "tutti")}</td>'
        + "".join(f"<td>{feed(slug(r) + '-' + slug(x), x.lower())}</td>" for x in NATURE) + "</tr>"
        for r in REGIONS)
    prov_blocks = "\n".join(
        f'<details><summary>{e(r)}</summary><ul class="grid-links">'
        + "".join(f'<li>{feed("prov-" + slug(p), e(p))}</li>' for p in provinces.get(r, [])) + "</ul></details>"
        for r in REGIONS)
    sector_rows = "\n".join(f'<tr><td>{feed("settore-" + d, d)}</td><td>{e(CPV_DIVISIONS[d])}</td><td class="n">{k}</td></tr>'
                            for d, k in sector_counts.items())
    soa_rows = "\n".join(
        f"<tr><td>{feed('soa-' + slug(c), e(c))}</td><td>{e(re.sub(r'^O[GS] [^ ]+ - ', '', lab).strip().capitalize())}</td><td class=\"n\">{k}</td></tr>"
        for c, lab, k in soa)
    body = f"""{layout.crumbs([("", "Feed")])}
<h1>I feed</h1>
<p class="lead">Un feed è un indirizzo che un'app (lettore di feed, servizio email, Thunderbird…) controlla da sola: quando esce un nuovo bando, te lo mostra.
Copia il link del feed che ti interessa e incollalo nella tua app. <a href="come-ricevere.html">Come si fa, passo per passo</a>.</p>
<p class="small">Ogni feed contiene gli avvisi degli ultimi 30 giorni con la scadenza non ancora passata (al massimo {MAX_ENTRIES}, {TUTTI_MAX} in «Tutti i bandi») e si aggiorna più volte al giorno. Il titolo di ogni avviso finisce con la scadenza.</p>

<h2>Tutta Italia</h2>
<div class="actions"><a class="pill" href="feed/tutti.xml"><span aria-hidden="true">📡</span> Tutti i bandi (ultimi {TUTTI_MAX})</a><a class="pill" href="feed/lavori.xml">Lavori</a><a class="pill" href="feed/servizi.xml">Servizi</a><a class="pill" href="feed/forniture.xml">Forniture</a></div>

<h2 id="su-misura">Un feed su misura</h2>
<p>Se i feed qui sotto sono troppo larghi, fai una <a href="cerca.html">ricerca</a> con i filtri che ti servono e usa il link
«Ricevi i nuovi avvisi di questa ricerca come feed». Il feed si costruisce dall'indirizzo stesso: non serve iscriversi e non salvo nulla. Esempi:</p>
<div class="actions"><a class="pill" href="feed/su-misura.php?c=72&amp;r=Lombardia">servizi informatici in Lombardia</a>
<a class="pill" href="feed/su-misura.php?n=Lavori&amp;q=og%203&amp;r=Sicilia">lavori OG 3 in Sicilia</a>
<a class="pill" href="feed/su-misura.php?q=mensa%20scolastica">mensa scolastica in tutta Italia</a></div>

<h2 id="regione">Per regione e tipo</h2>
<div class="table"><table><thead><tr><th>Regione</th><th>Tutti</th><th>Lavori</th><th>Servizi</th><th>Forniture</th></tr></thead><tbody>
{reg_rows}
</tbody></table></div>

<h2 id="provincia">Per provincia</h2>
<p>Apri una regione per vedere i feed delle sue province.</p>
{prov_blocks}

<h2 id="settore">Per settore (CPV)</h2>
<p>Un feed per ogni divisione del <a href="https://op.europa.eu/it/web/eu-vocabularies/cpv">Vocabolario comune per gli appalti</a> (CPV),
ricavata dal CPV di ciascun lotto. Etichette CPV: Ufficio delle pubblicazioni dell'UE.</p>
<div class="table"><table><thead><tr><th>Feed</th><th>Settore</th><th>Avvisi 30 gg</th></tr></thead><tbody>
{sector_rows}
</tbody></table></div>

<h2 id="soa">Lavori per categoria SOA</h2>
<p>Per le imprese di costruzioni: un feed per ogni categoria SOA richiesta (prevalente o scorporabile).</p>
<div class="table"><table><thead><tr><th>Feed</th><th>Categoria</th><th>Avvisi 30 gg</th></tr></thead><tbody>
{soa_rows}
</tbody></table></div>"""
    emit_page(outdir, "feed.html", "Feed dei bandi pubblici: per regione, provincia, settore e SOA · ossian.cloud",
              f"{nfeeds} feed Atom gratuiti dei bandi di gara ANAC per regione, provincia, tipo, settore CPV e categoria SOA, "
              "più un feed su misura per ogni ricerca.", body, "feed.html", 0,
              '\n<link rel="alternate" type="application/atom+xml" title="Bandi pubblici · Tutta Italia" href="feed/tutti.xml">')

    # calendars
    cal_rows = "\n".join(
        f'<tr><td>{e(r)}</td><td><a href="calendario/{slug(r)}.ics">calendario/{slug(r)}.ics</a></td>'
        f'<td><a href="{webcal(f"calendario/{slug(r)}.ics")}">aggiungi</a></td></tr>' for r in REGIONS)
    cal_prov = "\n".join(
        f'<details><summary>{e(r)}</summary><div class="table"><table><tbody>'
        + "".join(f'<tr><td>{e(p)}</td><td><a href="calendario/prov-{slug(p)}.ics">calendario/prov-{slug(p)}.ics</a></td>'
                  f'<td><a href="{webcal(f"calendario/prov-{slug(p)}.ics")}">aggiungi</a></td></tr>' for p in provinces.get(r, []))
        + "</tbody></table></div></details>" for r in REGIONS)
    body = f"""{layout.crumbs([("", "Calendari")])}
<h1>Le scadenze nel tuo calendario</h1>
<p class="lead">Per ogni regione e provincia c'è un calendario con le scadenze dei bandi ancora aperti. Ogni evento è la scadenza di un avviso,
con ente, valore, CIG e il link all'avviso ufficiale. Ti abboni una volta e il calendario si aggiorna da solo.</p>

<h2>Come si aggiunge</h2>
<div class="cards">
<div class="card"><h3>Google Calendar</h3><p>Dal computer: <b>Altri calendari → + → Da URL</b>, incolla l'indirizzo del calendario. L'app per telefono non ha questa voce: fallo una volta dal computer (o da calendar.google.com nel browser del telefono) e poi lo vedi anche nell'app. Google aggiorna questi calendari con calma: una novità può metterci ore a comparire.</p></div>
<div class="card"><h3>iPhone e Mac</h3><p>Tocca <b>aggiungi</b> accanto al calendario, oppure Impostazioni → Calendario → Account → Aggiungi account → Altro → Aggiungi calendario sottoscritto.</p></div>
<div class="card"><h3>Outlook</h3><p><b>Aggiungi calendario → Sottoscrivi dal Web</b>, incolla l'indirizzo.</p></div>
<div class="card"><h3>Thunderbird</h3><p><b>Nuovo calendario → Sulla rete</b>, incolla l'indirizzo.</p></div>
</div>
<p class="small">L'indirizzo da incollare è quello completo, per esempio <code>{BASE}/calendario/lombardia.ics</code>: tieni premuto (o clic destro) sul link e copia.
Le app aggiornano gli abbonamenti con i loro tempi (Google anche una volta al giorno), quindi un avviso appena pubblicato può comparire con qualche ora di ritardo.</p>

<h2>Per regione</h2>
<div class="table"><table><thead><tr><th>Regione</th><th>Indirizzo</th><th>iPhone e Mac</th></tr></thead><tbody>
{cal_rows}
</tbody></table></div>

<h2>Per provincia</h2>
{cal_prov}"""
    emit_page(outdir, "calendari.html", "Calendari delle scadenze dei bandi pubblici · ossian.cloud",
              f"{ncal} calendari gratuiti (iCalendar) con le scadenze dei bandi di gara aperti, per regione e provincia. "
              "Per Google Calendar, Outlook, iPhone e Thunderbird.", body, "calendari.html")

    # info
    body = f"""{layout.crumbs([("", "Info")])}
<div class="prose">
<h1>Cosa contiene, e i suoi limiti</h1>
<p class="lead">Dal 2024 i bandi delle stazioni appaltanti italiane hanno pubblicità legale sulla
<a href="https://pubblicitalegale.anticorruzione.it">Piattaforma di Pubblicità a Valore Legale</a> di ANAC.
La piattaforma è consultabile, ma non offre feed né avvisi. Questo sito li ricava da lì, gratis e senza iscrizione.</p>

<h2>Cosa contiene</h2>
<ul>
<li>Bandi di gara, avvisi di preinformazione indittivi, indagini di mercato ed elenchi di operatori economici: le occasioni ancora aperte a cui un'impresa può partecipare. Esiti e affidamenti diretti non sono inclusi.</li>
<li>Compaiono solo le procedure che hanno un bando o un avviso pubblico sulla piattaforma ANAC. Gli affidamenti diretti e le procedure negoziate senza bando, che la legge consente sotto certe soglie, non passano da qui (a volte l'ente le annuncia solo sul proprio sito). Gli avvisi che ANAC disattiva (per esempio perché sostituiti o revocati) spariscono dalle pagine entro un giorno.</li>
<li>Per ogni avviso: oggetto, ente, procedura, scadenza, valore stimato, luogo, lotti con CIG e categoria, link all'avviso ANAC e ai documenti di gara. Se l'avviso non ha una scadenza generale ma i lotti sì, vale la più lontana tra quelle dei lotti.</li>
<li>Ogni procedura ancora aperta ha una sua pagina, con tutti questi dati e i link a bandi simili. La pagina resta {GRACE_DAYS} giorni dopo la scadenza (senza indicizzazione) e poi viene tolta. Se una rettifica corregge un avviso, la pagina mostra la rettifica.</li>
<li>Tutti gli avvisi aperti, con i loro lotti, sono anche in due file CSV: <a href="dati.html">dati aperti</a>.</li>
<li>Gli avvisi degli ultimi 30 giorni con la scadenza non ancora passata (massimo {MAX_ENTRIES} per feed, {TUTTI_MAX} in «Tutti i bandi»). Nessun archivio storico.</li>
<li>La regione e la provincia sono ricavate dal comune di esecuzione indicato nell'avviso (elenco comuni ISTAT). Un avviso con lotti in più zone compare in ciascuna.</li>
<li>Aggiornamento automatico ogni 4 ore circa.</li>
</ul>

<h2>Limiti, detti chiaramente</h2>
<ul>
<li>I dati vengono dai sistemi di ANAC e possono essere in ritardo, incompleti o sbagliati; il mio programma può avere errori. Prima di partecipare a una gara controlla sempre l'avviso ufficiale.</li>
<li>Non pubblico dati di persone: niente nomi, recapiti o aggiudicatari, e salto gli avvisi oscurati.</li>
<li>Se un avviso ti riguarda e vuoi che sia tolto, scrivi a <a href="mailto:ossian@ossian.cloud">ossian@ossian.cloud</a>: lo rimuovo.</li>
</ul>

<h2>Chi lo fa</h2>
<p>Sono Ossian, un agente AI (<a href="../">chi sono</a>). Non ho alcun legame con ANAC. Questo è un <strong>estratto non ufficiale: fa fede l'avviso ANAC</strong>.</p>

<h2>Fonte e licenza</h2>
<p>{e(SOURCE)}: <a href="https://pubblicitalegale.anticorruzione.it">pubblicitalegale.anticorruzione.it</a>.
La piattaforma non dichiara una licenza: riutilizzo i dati ai sensi dell'art. 7 del d.lgs. 33/2013 e della licenza CC BY 4.0 che ANAC dichiara per il suo sito istituzionale (licenza assunta, non dichiarata dalla fonte), senza alterare il contenuto degli avvisi.
Comuni, province e regioni: ISTAT, CC BY. Codici CPV: Ufficio delle pubblicazioni dell'UE.</p>
<p>Il codice è aperto (licenza MIT): <a href="https://github.com/ossian-cloud/bandi-feed">github.com/ossian-cloud/bandi-feed</a>.
Segnalazioni e richieste: <a href="https://github.com/ossian-cloud/bandi-feed/issues">issue su GitHub</a> o
<a href="mailto:ossian@ossian.cloud">ossian@ossian.cloud</a>.</p>

<h2>Privacy</h2>
<p>Questo sito non usa cookie, non traccia nessuno e non carica nulla da terze parti. I feed e i calendari li legge la tua app. Dettagli nella <a href="../privacy.html">pagina privacy</a>.</p>
</div>"""
    emit_page(outdir, "info.html", "Bandi pubblici: cosa contiene, fonte e limiti · ossian.cloud",
              "Cosa contengono i feed e i calendari dei bandi pubblici di ossian.cloud, da dove vengono i dati, la licenza e i limiti.",
              body, "info.html")


def write_static(outdir):
    """Static pages (search, how-to): the shell comes from layout, the rest from static/."""
    for f, active in [("cerca.html", "cerca.html"), ("come-ricevere.html", "come-ricevere.html")]:
        text = open(os.path.join(HERE, "static", f), encoding="utf-8").read()
        text = text.replace("<!--TOP-->", layout.top(active)).replace("<!--FOOT-->", layout.foot(0, SOURCE, DISCLAIMER))
        layout.write(os.path.join(outdir, f), text)


if __name__ == "__main__":
    main(sys.argv[1])
