"""Readable titles for notice pages. ANAC objects are often 150+ characters, half of them in capitals, and
open with procedural boilerplate ("Procedura aperta ai sensi dell'art. 71 del D.Lgs. 36/2023 per l'affidamento
del..."), so what a search result shows is the boilerplate. These helpers only reformat the official text:
they drop the boilerplate in front of the real object and fix the case. They never add words."""
import csv
import os
import re

REF = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ref")

SMALL = {"di", "del", "della", "dei", "delle", "degli", "dello", "dell", "e", "ed", "per", "a", "al", "alla", "ai",
         "alle", "in", "da", "dal", "con", "su", "sul", "sulla", "nel", "nella", "il", "la", "lo", "le", "gli", "i", "un", "una", "d", "l"}
# Where the real object usually starts once the boilerplate is gone.
CORE = (r"servizi[oa]?|fornitur[ae]|lavori|accordo quadro|concession[ei]|noleggio|progettazione|manutenzione|"
        r"gestione|realizzazione|acquisto|acquisizione|polizz[ae]|copertur[ae] assicurativ[ae]|"
        r"intervent[oi]|opere|incaric[oh]i?|costruzione|ristrutturazione|riqualificazione|"
        r"locazione|vendita|alienazione|individuazione|istituzione|formazione|aggiornamento|trasporto")
OPENER = re.compile(r"^(procedura|gara|affidamento|bando|avviso|per\b|indagine|rdo|richiesta|appalto|"
                    r"accordo quadro\b.{0,40}\bper\b)", re.I)
LAW = re.compile(r"\s*[,(]?\s*(ai sensi|ex art|ex artt|ex\. art|sensi dell|di cui all|secondo quanto previsto)"
                 r"[^(]{0,160}?(d\.?\s?lgs\.?\s*(n\.?\s*)?\d+\s*(/|del)\s*[\d.]*\d{4}|codice( dei contratti)?)"
                 r"(\s*e\s*s\.?m\.?i\.?|\s*e\s*ss\.?\s*mm\.?\s*i*\.?\s*ii\.?)?\s*\)?,?", re.I)
TAIL = re.compile(r"\s*[-–—,.(]*\s*\b(CUP|CIG|CUI|CPV)\b\s*[:n.°]*\s*[A-Z0-9].*$")
CODE = re.compile(r"^(\(\s*[\w./-]+\s*\)|[A-Za-z]*\d[\w./-]*?|(bando|rda|rdo)\s+n?°?\s*[A-Z]*\d[\w./-]*\.?)[\s_:–-]+(?=\S)", re.I)


def _places():
    """Official spellings of municipalities, provinces and regions (ISTAT), to undo the lower-casing of a shouting
    object. Multi-word names are distinctive enough to restore anywhere; single words only after a place
    preposition ("di lugo"), and never the ones that are also common words ("campo di calcio")."""
    with open(os.path.join(REF, "place-words-excluded.txt"), encoding="utf-8") as f:
        common = {w.strip() for w in f if w.strip() and not w.startswith("#")}
    names, regions = set(), set()
    with open(os.path.join(REF, "comuni.csv"), encoding="latin-1", newline="") as f:
        rows = csv.reader(f, delimiter=";")
        next(rows)
        for r in rows:
            if len(r) >= 12:
                names |= {r[6].strip(), r[11].split("/")[0].strip()}
                regions.add(r[10].split("/")[0].strip())
    multi, single = {}, {}
    for n in names | regions:
        if not n or n.lower() in common:
            continue
        distinctive = re.search(r"[\s'’-]", n) or (n in regions and n != "Marche")  # 'marche' is also 'brands'
        (multi if distinctive else single)[n.lower()] = n
        if "-" in n:  # 'friuli venezia giulia', 'emilia romagna'
            multi[n.lower().replace("-", " ")] = n.replace("-", " ")
    by_len = lambda d: "|".join(re.escape(k) for k in sorted(d, key=len, reverse=True))
    anywhere = re.compile(rf"(?<![\w'’])({by_len(multi)})(?![\w'’])")
    after = re.compile(rf"(\b(?:di|a|ad|in|da|comune di|provincia di|regione|citt[àa] di|presso)\s+)({by_len(single)})(?![\w'’])")
    pair = re.compile(rf"(?<![\w'’])({by_len(single)})(\s?[-/]\s?)({by_len(single)})(?![\w'’])")
    return multi, single, anywhere, after, pair


_MULTI, _SINGLE, _ANYWHERE, _AFTER, _PAIR = _places()


def restore_places(s):
    """'stadio muccinelli di lugo' -> 'stadio muccinelli di Lugo'."""
    s = _ANYWHERE.sub(lambda m: _MULTI[m.group(1)], s)
    s = _AFTER.sub(lambda m: m.group(1) + _SINGLE[m.group(2)], s)
    return _PAIR.sub(lambda m: _SINGLE[m.group(1)] + m.group(2) + _SINGLE[m.group(3)], s)  # 'lecce-brindisi', 'roma/latina'


# Acronyms that stay upper case in a shouting title (none of them is also an Italian word: not ARPA, the harp in AFAM calls)
ACRONYMS = {"ASL", "ASP", "AOU", "ASST", "ATS", "AUSL", "ULSS", "IRCCS", "INPS", "INAIL", "ANAS", "RFI", "ATER", "IPAB",
            "CUC", "SUA", "ARPAL", "ARPAE", "ARPAC", "PNRR", "CIS", "CUP", "CIG", "DPI", "TPL", "ICT", "PON", "POR",
            "FESR", "FSE", "FSC", "ZES", "ERP", "RSA", "PEBA", "HVAC", "LED", "GPL", "PUMS", "PSR", "CED", "CNR", "ENEA",
            "INFN", "INAF", "ISS", "ERSU", "ATO", "TARI", "IMU", "CRI", "ZSC", "ZPS", "SPA", "SRL", "SCARL", "UE", "ATI",
            "RTI", "RUP", "DL", "PEC", "SIT", "NUE", "CSE", "CSP", "PFTE", "UOC", "UOS", "TAC", "RMN", "PET", "CUAF", "SPV", "CIPE", "CIPESS",
            "RCA", "RCT", "RCO", "IVA", "PSC", "OEPV", "CER", "CAM", "DUVRI", "CSA", "PEF", "PNC", "FEASR", "FEAMPA", "ZTL",
            "GNL", "SPID", "CIE", "TUEL", "CCNL"}


def upperish(s):
    letters = [c for c in s if c.isalpha()]
    return bool(letters) and sum(c.isupper() for c in letters) > 0.6 * len(letters)


def sentence_case(s):
    """Lower-case a shouting text, keeping things that look like codes or acronyms with dots (S.P.A., D.LGS.)."""
    s = accents(s)
    if not upperish(s):
        return s[:1].upper() + s[1:]
    out = []
    for w in re.split(r"(\s+)", s):
        core = w.strip("“”\"'’(),;:.")
        keep = (any(c.isdigit() for c in core) and any(c.isalpha() for c in core)) or re.fullmatch(r"([A-Z]\.){2,}[A-Z]?\.?", core) \
            or core in ACRONYMS
        out.append(w if keep else w.lower())
    s = restore_places("".join(out))
    s = re.sub(r"\barpa(?= [A-Z])", "ARPA", s)  # the agency before its region ("ARPA Campania"), not the harp
    s = re.sub(r"([.!?]\s+)(\w)", lambda m: m.group(1) + m.group(2).upper(), s)  # a new sentence
    s = re.sub(r"\(([a-z]{2})\)", lambda m: f"({m.group(1).upper()})", s)  # province codes: (so) -> (SO)
    i = next((i for i, c in enumerate(s) if c.isalpha()), 0)
    return s[:i] + s[i:i + 1].upper() + s[i + 1:]


def name_case(s):
    """'COMUNE DI SAN GREGORIO MAGNO' -> 'Comune di San Gregorio Magno'; mixed-case names are left alone."""
    s = accents(s)
    if not upperish(s):
        return s
    words = re.split(r"(\s+|-|/|['’])", s)
    out = []
    for i, w in enumerate(words):
        lw = w.lower()
        if not w.strip() or w in "-/'’":
            out.append(w)
        elif "." in w or (any(c.isdigit() for c in w)) or w in ("SPA", "SRL", "SCARL", "ASL", "ASP", "AOU", "ATS", "ASST", "INPS", "INAIL", "ANAS", "RFI", "ATER", "IPAB", "CUC", "SUA", "ARPA", "ACI", "AUSL", "ULSS", "ASM", "ACP", "IRCCS", "ESTAR"):
            out.append(w)
        elif re.fullmatch(r"«[A-Z]{2,5}»|\([A-Z]{2,5}\)", w):  # «VC», (ASST): a code on its own
            out.append(w)
        elif re.fullmatch(r"[IVX]{2,6}", w):  # roman numerals: "Papa Giovanni XXIII", "Federico II" (13 Nov 2026 audit)
            out.append(w)
        elif lw in SMALL and i > 0:
            out.append(lw)
        else:
            k = 1 if lw[:1] in "«\"(" else 0  # «SAN MATTEO» -> «San Matteo»
            out.append(lw[:k + 1].upper() + lw[k + 1:])
    return "".join(out)


def core_object(oggetto, ente=""):
    """The object without codes, the ente's own name, procedural boilerplate, legal references and CUP/CIG tails."""
    s = " ".join((oggetto or "").replace("`", "'").split()).strip(" -–")
    for _ in range(2):
        s = CODE.sub("", s, count=1).strip()
    if ente and s.upper().startswith(ente.upper()):
        s = s[len(ente):].lstrip(" -–:,.")
    s = LAW.sub(" ", s)
    s = TAIL.sub("", s)
    if not re.match(rf"({CORE})\b", s, re.I):
        o = OPENER.match(s) or re.search(r"\b(procedura|gara|affidamento)\b", s[:100], re.I)
        m = o and re.search(rf"\b({CORE})\b", s[o.start() + 1:], re.I)
        if m and m.start() < 260:
            s = s[o.start() + 1 + m.start():]
    s = " ".join(re.sub(r"[“”\"«»]", "", s).split()).strip(" -–,.;:")
    return s or " ".join((oggetto or "").split())


def cut(s, n):
    """At most n characters, at a word boundary, without a dangling preposition or punctuation."""
    if len(s) <= n:
        return s
    words = s[:n].split()[:-1] if not s[n:n + 1].isspace() else s[:n].split()
    while words and (words[-1].lower().strip("'’") in SMALL or words[-1] in "-–,"):
        words.pop()
    return " ".join(words).rstrip(",;:-–(") + "…"


def short_ente(ente):
    """A short, readable name of the contracting body for titles."""
    e = ente.split(";")[0].strip()
    e = re.sub(r"^(?:IRCCS|C\.?U\.?C\.?)\s+-\s+(?=.{12})", "", e)  # a generic type first: the name follows
    if " - " in e and len(e) > 40:
        e = e.split(" - ")[0]
    e = re.sub(r"\s*(SOCIETA'|SOCIETÀ|società)\s+PER\s+AZIONI\b|\s+S\.?P\.?A\.?$|\s+S\.?R\.?L\.?$|\s+SCARL$", "", e, flags=re.I).strip(" ,-")
    return name_case(e)


BUYER = re.compile(r"^comune di ([^()\-–:.,]{2,40}?)\s*(\([A-Z]{2}\))?\s*[-–:.]\s*", re.I)


def notice_title(oggetto, ente, place="", limit=84, room=64):
    """'{object} - {ente}, {place}': the object first, up to room characters, then the ente with its place, the ente
    alone or the place alone, whichever first keeps the whole within limit; otherwise the object alone. A search
    result shows about 60 characters and people search for what is bought, so the object must not give way
    (it got 30-45 characters before 2026-10-26). The ente is in the description and the page anyway.
    A central purchasing body buying for a town usually starts the object with 'COMUNE DI X -': then the
    town is the more useful name."""
    who = short_ente(ente)
    place = place.split("/")[0]  # South Tyrol: 'Appiano Sulla Strada del Vino/Eppan An Der Weinstrasse'
    m = BUYER.match(core_object(oggetto, ente))
    if m and not who.lower().startswith("comune"):
        who, oggetto, ente = name_case("COMUNE DI " + m.group(1).upper()), core_object(oggetto, ente)[m.end():], ""
    place = place if place and place.lower() not in who.lower() else ""
    who = cut(who, 40)
    full = sentence_case(core_object(oggetto, ente))
    obj = cut(full, room)
    for tail in (place and f"{who}, {place}", who, place):
        if tail and len(obj) + 3 + len(tail) <= limit:
            return f"{obj} - {tail}"
    # Suppliers search by place too: keep it, or a short ente (most name their town), by shortening the object a little.
    for tail in (place, who):
        if tail and limit - 3 - len(tail) >= 46:
            return f"{cut(full, limit - 3 - len(tail))} - {tail}"
    return obj


_ACC = {"a": "à", "e": "è", "i": "ì", "o": "ò", "u": "ù"}


def accents(s):
    """Shouting sources write accents as apostrophes: 'UNIVERSITA'' -> 'UNIVERSITÀ', 'PERCHE'' -> 'PERCHÉ'.
    Only on words of 3+ letters ending in a vowel and an apostrophe, so 'po'' and elisions (DELL') are left alone."""
    def fix(m):
        w, v = m.group(1), m.group(2)
        a = "é" if v.lower() == "e" and w.lower().endswith("ch") else _ACC[v.lower()]
        return w + (a.upper() if v.isupper() else a)
    return re.sub(r"\b([A-Za-z]{2,})([AEIOUaeiou])['’`](?=[\s,.;:)!?/»\"-]|$)", fix, s)
