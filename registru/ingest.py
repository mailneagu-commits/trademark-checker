"""
Construirea și actualizarea bazei de mărci din buletinele BOPI publicate pe osim.ro.

Sursele (2022 →): buletinele zilnice (cereri publicate), listele „cereri admise” (2023 →) și
buletinele lunare (cap. 1 înregistrate, cap. 2 respinse). Se procesează în ordine
cronologică, câte un PDF, iar fiecare PDF terminat e notat în `source_files`, ca o repornire
să continue de unde a rămas. Rulează într-un fir de fundal al serverului.
"""
import os
import re
import tempfile
import threading
import traceback
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

import requests

from bopi_parser import clean_goods_text, display_app, fix_record, parse_changes, parse_pdf, party_name
from db import Mark, MarkChange, MarkImage, SessionLocal, SourceFile, norm
import procedura

OSIM = "https://www.osim.ro"
INDEX_PAGE = OSIM + "/buletinul-oficial-de-proprietate-industriala-marci"
DAILY_URL = OSIM + "/images/Publicatii/Marci/{y}/bopi{d:%d%m%Y}.pdf"
START = date(2022, 1, 1)                 # buletine zilnice + formatul lunar actual
ARCHIVE_START = int(os.environ.get("ARCHIVE_START", "2001"))   # arhiva lunară mai veche
UA = {"User-Agent": "Mozilla/5.0 (registru marci; contact: protectmark)"}

STATUS = {
    "published":  "Cerere publicată",
    "admitted":   "Admisă la înregistrare",
    "registered": "Înregistrată",
    "rejected":   "Respinsă",
}
_RANK = {"Cerere publicată": 1, "Admisă la înregistrare": 2, "Respinsă": 3, "Înregistrată": 4}
CHAPTER_LABEL = {
    "published":  "Cereri de marcă publicate",
    "admitted":   "Cereri de marcă admise la înregistrare",
    "registered": "Mărci înregistrate",
    "rejected":   "Cereri de marcă respinse",
}

job: Dict = {"running": False, "current": "", "done": 0, "total": 0, "marks": 0,
             "started_at": None, "finished_at": None, "error": ""}
_lock = threading.Lock()


# ── Lista surselor ──────────────────────────────────────────────────────────────

def _month_end(y: int, m: int) -> date:
    return (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))


def list_sources(today: Optional[date] = None) -> List[Dict]:
    today = today or date.today()
    out: List[Dict] = []
    html = requests.get(INDEX_PAGE, headers=UA, timeout=60).text
    for href in sorted(set(re.findall(r'href="([^"]+\.pdf)"', html))):
        url = href if href.startswith("http") else OSIM + href
        name = href.rsplit("/", 1)[-1].lower()
        m = re.match(r"cereri_admise_(\d{2})(\d{2})(\d{4})(?:_[a-z]*)?\.pdf$", name)   # și „…_.pdf”, „…_s.pdf”
        if m:
            d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            if d >= START:
                out.append({"url": url, "kind": "admise", "date": d,
                            "label": f"Cereri admise {d:%d.%m.%Y}"})
            continue
        ym = _archive_month(href)
        if ym:
            y, mo, part = ym
            if y < ARCHIVE_START:
                continue
            dm = mo - 2 if mo > 12 else mo          # nr. 13 / 14 din 2006 → noiembrie / decembrie
            out.append({"url": url, "kind": "monthly", "date": _month_end(y, dm),
                        "label": f"BOPI {mo:02d}/{y}{part}"})
            # Tabelele aceluiași buletin (transferuri, reînnoiri, radieri...) — pas separat.
            out.append({"url": url + "#changes", "kind": "changes", "date": _month_end(y, dm),
                        "label": f"BOPI {mo:02d}/{y}{part}"})
    # Buletinele lunare 09–10/2022 au și fișierul întreg, și părțile lui: părțile se sar (dubluri).
    whole = {(x["kind"], x["date"]) for x in out if x["kind"] in ("monthly", "changes") and " partea" not in x["label"]}
    out = [x for x in out if " partea" not in x["label"] or (x["kind"], x["date"]) not in whole]
    d = START
    while d <= today:
        if d.weekday() < 5:
            out.append({"url": DAILY_URL.format(y=d.year, d=d), "kind": "daily", "date": d,
                        "label": f"BOPI {d:%d.%m.%Y}"})
        d += timedelta(days=1)
    out += _application_archive(html)
    # Buletine de cereri care există pe server, dar nu apar în nicio pagină a arhivei (toate cele din 2016 —
    # pagina „2016” trimite la fișierele din 2017 —, plus februarie 2018), găsite după tiparul numelor vecine.
    import json as _json
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "cereri_nelistate.json")) as f:
            # [data publicării, url] — o zi poate avea două fișiere; o parte se numesc „bopi DDMMYYYY.pdf”
            # după data depunerii (cu spațiu în nume), nu după tiparul „cereri_depuse…”.
            for ds, url in _json.load(f):
                d = date.fromisoformat(ds)
                out.append({"url": url, "kind": "daily", "date": d, "label": f"BOPI {d:%d.%m.%Y}"})
    except OSError:
        pass
    # Întâi perioada curentă (2022 →), cronologic; apoi arhiva, de la nou la vechi, ca mărcile
    # valabile recente să apară primele. Aceeași zi: publicare, admitere, buletin lunar, tabele.
    order = {"daily": 0, "admise": 1, "monthly": 2, "changes": 3}
    cur = sorted((x for x in out if x["date"] >= START), key=lambda s: (s["date"], order[s["kind"]], s["url"]))
    old = sorted((x for x in out if x["date"] < START), key=lambda s: (-s["date"].toordinal(), order[s["kind"]], s["url"]))
    return cur + old


_LUNI = {"ian": 1, "feb": 2, "mar": 3, "apr": 4, "mai": 5, "iun": 6, "iul": 7, "aug": 8, "sep": 9,
         "oct": 10, "noi": 11, "nov": 11, "dec": 12}


def _application_date(href: str) -> Optional[date]:
    """Data publicării unui buletin de cereri din arhivă: cereri_depuse01022013_publicate08022013.pdf,
    BOPI-28.08.2019.pdf, bopi31052021.pdf, bopi12_sp50_9dec.pdf, bopi 8_sp32_11august2011.pdf, bopi2811.pdf."""
    name = href.rsplit("/", 1)[-1].lower()
    ya = re.findall(r"/(\d{4})m?/", href)
    fy = int(ya[-1]) if ya else None
    m = re.search(r"publicat\w*?[-_]?(\d{2})[.\-_]?(\d{2})[.\-_]?(\d{4})", name) or \
        re.search(r"(?<!\d)(\d{2})[.\-_]?(\d{2})[.\-_]?(20\d{2})(?!\d)", name)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.search(r"(?<!\d)(\d{1,2})(ian|feb|mar|apr|mai|iun|iul|aug|sep|oct|noi|nov|dec)[a-z]*(20\d{2})?", name)
        if m:
            d, mo, y = int(m.group(1)), _LUNI[m.group(2)], int(m.group(3) or fy or 0)
        else:
            # bopi2811.pdf, bopi24.12.pdf, bopi25_08.pdf, bopi101219.pdf, bopi05.12.19.pdf
            m = re.search(r"bopi[-_ ]?(\d{2})[._]?(\d{2})(?:[._]?(\d{2}))?\.pdf$", name)
            if m and (m.group(3) or fy) and 1 <= int(m.group(2)) <= 12:
                d, mo, y = int(m.group(1)), int(m.group(2)), 2000 + int(m.group(3)) if m.group(3) else fy
            else:
                # bopi_12_51.pdf, bopi12_sp50_2011.pdf — doar luna (nr. special): ultima zi a lunii.
                m = re.search(r"bopi[_ ]?(\d{1,2})_(?:sp)?\d{2}", name)
                if not m or not fy or not 1 <= int(m.group(1)) <= 12:
                    return None
                return _month_end(fy, int(m.group(1)))
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def _application_archive(index_html: str) -> List[Dict]:
    """Cererile de marcă publicate 2010–2021 (buletine speciale săptămânale, apoi zilnice), din arhiva
    „Cereri de înregistrare marcă” — buletinul lunar are doar mărcile înregistrate, deci cererile
    respinse / retrase / neînregistrate (ex. EcoWay, M 2010 08636) apar numai aici."""
    out: List[Dict] = []
    pages = sorted(set(h.replace("&amp;", "&") for h in re.findall(r'href="([^"]+)"', index_html)
                       if re.search(r"cereri-de-inregistrare-marca-20(1\d|2[01])\b", h)))
    seen = set()
    for pg in pages:
        try:
            html = requests.get(pg if pg.startswith("http") else OSIM + pg, headers=UA, timeout=60).text
        except Exception as e:
            print(f"[INGEST] arhiva cereri {pg}: {type(e).__name__}")
            continue
        for href in re.findall(r'href="([^"]+\.pdf)"', html, re.I):
            if "Publicatii" not in href or "ind_geo" in href.lower() or "172.16." in href:
                continue
            url = href if href.startswith("http") else OSIM + href
            if url in seen:
                continue
            seen.add(url)
            d = _application_date(url)
            if d is None or not (date(2010, 1, 1) <= d < START):
                if d is None:
                    print(f"[INGEST] arhiva cereri: dată necunoscută {url}")
                continue
            out.append({"url": url, "kind": "daily", "date": d, "label": f"BOPI {d:%d.%m.%Y}"})
    return out


def _archive_month(href: str):
    """(an, lună, parte) pentru un buletin lunar: mrc_12_2025.pdf, mrc_12-partea-II_2022.pdf,
    mrc_01_09_full.pdf, mrc_01-17.pdf, mrc_8_2016.pdf, mrc1201.pdf, mrc01041.pdf …"""
    name = href.rsplit("/", 1)[-1].lower()
    if not name.startswith("mrc"):
        return None
    folder = href.rsplit("/", 2)[-2] if href.count("/") >= 2 else ""
    fy = re.match(r"^(\d{4})m?$", folder)
    m = re.match(r"mrc_(\d{1,2})[-_](?:partea-(\w+)_)?(\d{4})\.pdf$", name)
    if m:
        return int(m.group(3)), int(m.group(1)), (f" partea {m.group(2).upper()}" if m.group(2) else "")
    # mrc_01_2026_b.pdf, mrc_07a_2022.pdf — partea marcată cu literă.
    m = re.match(r"mrc_(\d{1,2})([a-z])?_(\d{4})(?:_([a-z]))?\.pdf$", name)
    if m and (m.group(2) or m.group(4)) and 1 <= int(m.group(1)) <= 12:
        return int(m.group(3)), int(m.group(1)), f" partea {(m.group(2) or m.group(4)).upper()}"
    # Buletin în două fișiere: mrc0502_1.pdf / mrc0502_2.pdf (05/2002), mrc0603i.pdf / mrc0603ii.pdf (06/2003).
    m = re.match(r"mrc_?(\d{2})(\d{2})(?:_(\d)|(i{1,3}))\.pdf$", name)
    if m and 1 <= int(m.group(1)) <= 12:
        part = "I" * int(m.group(3)) if m.group(3) else m.group(4).upper()
        return (int(fy.group(1)) if fy else 2000 + int(m.group(2))), int(m.group(1)), f" partea {part}"
    m = re.match(r"mrc_?(\d{1,2})[-_]?(\d{2})(?:\d)?(?:_full)?\.pdf$", name)
    if m:
        mo, yy = int(m.group(1)), int(m.group(2))
        # Anul din dosar are prioritate: 2007/mrc_09_07/mrc_09_09_full.pdf e BOPI 09/2007 (nume greșit la OSIM).
        ya = re.findall(r"/(\d{4})m?/", href)
        y = int(fy.group(1)) if fy else int(ya[-1]) if ya else 2000 + yy
        # 2006 a avut 14 numere: nr. 13 (30.11.2006) și nr. 14 (29.12.2006) — mrc1306.pdf, mrc1406.pdf.
        if 1 <= mo <= 12 or (y == 2006 and mo in (13, 14)):
            return y, mo, ""
    m = re.match(r"mrc_?(\d{1,2})[-_](\d{4})\.pdf$", name)
    if m and 1 <= int(m.group(1)) <= 12:
        return int(m.group(2)), int(m.group(1)), ""
    return None


# ── Salvarea unei mărci ─────────────────────────────────────────────────────────

def _add_years(iso: str, years: int) -> str:
    try:
        d = date.fromisoformat(iso)
        try:
            return d.replace(year=d.year + years).isoformat()
        except ValueError:
            return d.replace(year=d.year + years, day=28).isoformat()
    except ValueError:
        return ""


def _upsert(db, chapter: str, rec: Dict, src: Dict) -> None:
    rec = fix_record(rec)                      # diacriticele fonturilor vechi BOPI („Õi” → „şi”)
    app = rec["app_number"]
    m = db.get(Mark, app)
    if m is None and rec.get("_status_only"):
        return                      # respingere doar în tabel, pentru o cerere care nu e în bază
    if m is None:
        m = Mark(app_number=app, events=[], classes=[], goods={})
        db.add(m)
        db.flush()
    bdate = src["date"].isoformat()
    # Arhiva se procesează după buletinele noi: un buletin mai vechi decât ce știm deja despre
    # marcă doar completează câmpurile goale, nu le suprascrie.
    newest = max((e.get("date", "") for e in (m.events or [])), default="")
    is_newer = bdate >= newest
    # (151) apare la toate tipurile de buletin și e data de depozit a cererii.
    if rec.get("date_151") and not m.filing_date:
        m.filing_date = rec["date_151"]
    if rec.get("filing_date"):
        m.filing_date = rec["filing_date"]
    # Denumirea publicată + un text în plus (notificare / decizie OSIM tipărită în câmpul (540) al
    # capitolelor următoare): rămâne denumirea publicată, restul e declarație.
    if rec.get("name") and m.name and rec["name"] != m.name and rec["name"].startswith(m.name + " "):
        rest = rec["name"][len(m.name):].strip()
        if len(rest) > 40 and re.search(r"\bart\.?\s*\d|\bnr\.?\s*\d|OSIM|NOTIFICARE|drept exclusiv|Legea|"
                                        r"Comisi|contesta|refuz", rest, re.I):
            rec = dict(rec, name=m.name, disclaimer=rec.get("disclaimer") or rest)
    # Denumirea din buletinul zilnic (cererea publicată, cu tabelul-sumar) e cea de referință: capitolele
    # următoare (admise, înregistrate) n-o mai înlocuiesc — acolo fișa are adesea text OSIM în (540).
    published = CHAPTER_LABEL["published"]
    keep_name = chapter != "published" and bool(m.name) and \
        any(e.get("chapter") == published and e.get("name") for e in (m.events or []))
    for f in ("name", "representative", "representative_address", "vienna", "colors", "disclaimer"):
        if f == "name" and keep_name:
            continue
        if f == "name" and chapter == "published" and rec.get("name") and \
                not any(e.get("chapter") == CHANGE_LABEL["representation"] for e in (m.events or [])):
            m.name = rec["name"]           # și la recitirea unui buletin mai vechi decât ultimul eveniment
            continue
        if rec.get(f) and (is_newer or not getattr(m, f)):
            setattr(m, f, rec[f])
    if rec.get("holder") and not m.holder:
        m.holder, m.holder_address = rec["holder"], rec.get("holder_address") or rec["holder"]
    if rec.get("goods") and (is_newer or not m.goods):
        m.goods = rec["goods"]
        m.classes = rec["classes"]
    # Denumirea se păstrează întreagă, oricât de lungă (cerință: nicio denumire trunchiată).
    m.name, m.holder = (m.name or ""), (m.holder or "")
    m.representative = (m.representative or "")
    m.name_norm = norm(m.name)
    m.holder_norm = norm(m.holder)
    m.rep_norm = norm(m.representative)
    _current_rep(m)
    if chapter == "published" and not m.publication_date:
        m.publication_date = bdate
    if chapter == "registered":
        m.reg_number = rec.get("reg_number") or m.reg_number
        m.reg_date = m.reg_date if (m.reg_date and m.reg_date < bdate) else bdate
    new_status = STATUS.get(chapter, "")
    # O admitere publicată după o respingere (contestație admisă) schimbă starea înapoi în „Admisă”.
    if new_status and bdate >= (m.status_date or "") and \
            (_RANK.get(new_status, 0) >= _RANK.get(m.status, 0) or chapter == "rejected" or
             (chapter == "admitted" and m.status == "Respinsă" and bdate > (m.status_date or ""))):
        if not (m.status == "Înregistrată" and chapter != "registered"):
            m.status, m.status_date = new_status, bdate
    elif new_status and not m.status:
        m.status, m.status_date = new_status, bdate
    if rec.get("image") and not m.has_image:
        db.merge(MarkImage(app_number=app, data=rec["image"], content_type="image/webp"))
        m.has_image = True
    m.mark_type = ("Combinată" if m.has_image and m.name else
                   "Figurativă" if m.has_image else "Verbală")
    ev = {"date": bdate, "bopi": src["label"], "chapter": CHAPTER_LABEL.get(chapter, chapter)}
    if rec.get("holder"):
        # Titularul la data acestui buletin — titularul afișat e cel din documentul cel mai recent.
        ev["holder"], ev["holder_address"] = rec["holder"], rec.get("holder_address") or rec["holder"]
    # Instantaneu pentru istoricul mărcii (ce s-a schimbat de la un document la altul).
    if rec.get("classes"):
        ev["classes"] = rec["classes"]
    if rec.get("name"):
        ev["name"] = rec["name"]
    if rec.get("reg_number"):
        ev["reg_number"] = rec["reg_number"]
    if rec.get("holder") or rec.get("name"):
        # Reprezentantul (740) la data documentului — gol = fără reprezentant; așa se vede în istoric
        # dacă un mandatar a fost înscris ulterior.
        ev["representative"] = rec.get("representative") or ""
    _add_event(m, ev)
    if chapter == "registered":
        _merge_stub(db, m)
        _apply_pending(db, m)
    _recompute_holder(m)
    m.expiry_date = expiry_of(m)
    procedura.apply(db, m, source="buletin " + src["label"])
    m.updated_at = datetime.utcnow()


def proc_daily() -> None:
    """Zilnic: trecerea termenelor — observații → examinare, opoziție → opoziție închisă."""
    from db import Mark, SessionLocal
    today = date.today().isoformat()
    db = SessionLocal()
    try:
        n = 0
        for m in db.query(Mark).filter(
                ((Mark.proc_status == procedura.OBS) & (Mark.obs_end < today)) |
                ((Mark.proc_status == procedura.OPP) & (Mark.opp_end < today)) |
                # cerere de peste 3 ani, rămasă în examinare fără nicio mențiune în buletinele lunare
                ((Mark.proc_status == procedura.EXAM) &
                 (Mark.filing_date < f"{int(today[:4]) - procedura.NOREG_YEARS}{today[4:]}")) |
                # înregistrată din TMview / radiată / retrasă din tabelele lunare, între timp
                (Mark.proc_status.in_(procedura.STATUSES) &
                 Mark.status.in_([procedura.REG, *procedura.TERMINAL]))):
            n += procedura.apply(db, m, source="trecerea termenului")
        db.commit()
        print(f"[PROC] Tranziții zilnice: {n}")
    finally:
        db.close()


def _apply_limitation(m: Mark, c: MarkChange) -> str:
    """Limitarea la cererea titularului: produsele claselor modificate se înlocuiesc cu lista
    nouă, clasele șterse dispar, celelalte rămân neschimbate."""
    import json as _json
    try:
        meta = _json.loads(c.old_value or "{}")
        goods = _json.loads(c.new_value or "{}")
    except ValueError:
        return ""
    obs, deleted = meta.get("obs", {}), set(meta.get("deleted", []))
    # O fișă BOPI ulterioară limitării (ex. marca înregistrată) are deja lista finală de produse:
    # limitarea recitită nu o mai suprascrie (doar se consemnează în istoric).
    later = [e for e in (m.events or []) if (e.get("date") or "") > (c.bulletin_date or "")
             and e.get("chapter") == CHAPTER_LABEL["registered"]]
    if later and m.goods:
        return "limitare reflectată în fișa din " + later[-1].get("bopi", "")
    cur = dict(m.goods or {})
    for k in deleted:
        cur.pop(k, None)
    for k, txt in goods.items():
        if k not in deleted and txt and obs.get(k, "modificată").startswith(("modific", "neschimb")):
            if obs.get(k, "").startswith("neschimb") and cur.get(k):
                continue
            cur[k] = txt
    classes = {int(k) for k in cur} | {int(k) for k, st in obs.items() if k not in deleted}
    classes -= {int(k) for k in deleted}
    m.goods = cur
    m.classes = sorted(classes)
    parts = []
    mod = [k for k, st in obs.items() if st.startswith("modific")]
    if mod:
        parts.append("clase restrânse: " + ", ".join(sorted(mod, key=int)))
    if deleted:
        parts.append("clase șterse: " + ", ".join(sorted(deleted, key=int)))
    parts.append("clase după limitare: " + ", ".join(str(x) for x in m.classes))
    return "; ".join(parts)


def _add_event(m: Mark, ev: Dict) -> None:
    """Adaugă evenimentul; dacă există deja (buletin recitit), îl completează cu informațiile noi."""
    key = (ev.get("date"), ev.get("bopi"), ev.get("chapter"))
    events = [dict(e) for e in (m.events or [])]
    for e in events:
        if (e.get("date"), e.get("bopi"), e.get("chapter")) == key:
            changed = False
            for k, v in ev.items():
                # „representative” gol înseamnă „fără reprezentant” — se păstrează și el.
                if (v not in (None, "", []) or (k == "representative" and k not in e)) and e.get(k) != v:
                    e[k] = v
                    changed = True
            if changed:
                m.events = events          # listă nouă → SQLAlchemy observă modificarea JSON
            return
    m.events = sorted(events + [ev], key=lambda e: e["date"])


def _recompute_holder(m: Mark) -> None:
    """Titularul curent = cel din documentul cu data cea mai recentă (buletin, cesiune, fuziune,
    schimbare de nume, reînnoire), indiferent de ordinea în care au fost citite buletinele.
    La aceeași dată: cesiunea / schimbarea de nume > buletinul mărcii > lista de reînnoiri."""
    ADDR = "Modificare adresă titular"
    evs = [e for e in (m.events or []) if e.get("holder")]
    # Schimbarea de adresă nu schimbă titularul (poate privi un co-titular) — dă doar adresa nouă.
    cands = [e for e in evs if e.get("chapter") != ADDR] or evs
    if not cands:
        return
    RANK = {"Cesiune": 4, "Fuziune": 4, "Modificare titular": 3}

    def prio(e):
        # La aceeași dată: cesiunea / fuziunea > schimbarea de nume > buletinul mărcii > reînnoirea.
        return RANK.get(e.get("chapter"), e.get("prio", 1))
    top = max(e["date"] for e in cands)
    same_day = [e for e in cands if e["date"] == top]
    if len(same_day) > 1:
        # Mai multe modificări în aceeași zi: urmăm lanțul vechi → nou — titularul final e cel care nu
        # apare ca titular „vechi” într-o altă modificare din ziua respectivă.
        befores = [norm(e.get("holder_before") or "") for e in same_day]
        final = [e for e in same_day if not any(norm(e["holder"]) and norm(e["holder"]) in b
                                                for b, o in zip(befores, same_day) if o is not e)]
        if final:
            same_day = final
    best = max(same_day, key=prio)
    addr = [e for e in evs if e.get("chapter") == ADDR and e["date"] >= best["date"]
            and norm(e["holder"]) == norm(best["holder"]) and e.get("holder_address")]
    if addr and best.get("chapter") != ADDR:
        best = dict(best, holder_address=max(addr, key=lambda e: e["date"])["holder_address"])
    if norm(best["holder"]) != norm(m.holder) or (best.get("holder_address") and best["holder_address"] != m.holder_address):
        m.holder = best["holder"]
        # Lista de reînnoiri are doar numele: păstrăm adresa cunoscută dacă e același titular.
        if best.get("holder_address"):
            m.holder_address = best["holder_address"]
        elif not m.holder_address.upper().startswith(best["holder"].upper()[:12]):
            m.holder_address = best["holder"]
        m.holder_norm = norm(m.holder)


def _apply_pending(db, m: Mark) -> None:
    """Modificările (transferuri, reînnoiri, radieri) publicate înainte ca marca să ajungă în bază —
    ex. o reînnoire din 2025 a unei mărci încărcate acum din arhiva 2015."""
    q = db.query(MarkChange).filter(MarkChange.applied == False)  # noqa: E712
    conds = [MarkChange.app_number == m.app_number]
    if m.reg_number:
        conds.append(MarkChange.reg_number == m.reg_number)
    from sqlalchemy import or_
    for c in q.filter(or_(*conds)).order_by(MarkChange.bulletin_date):
        _apply_change(db, m, c)


CHANGE_LABEL = {
    "renewal": "Reînnoire", "representation": "Modificarea reprezentării mărcii", "license": "Licență înscrisă",
    "limitation": "Limitare la cererea titularului", "radiated": "Radiată la cererea titularului",
    "withdrawn": "Cerere retrasă",
}


def _apply_change(db, m: Mark, c: MarkChange) -> None:
    label = CHANGE_LABEL.get(c.kind, c.kind)
    detail = ""
    holder_ev = {}
    if c.kind in ("Cesiune", "Fuziune", "Modificare titular", "Modificare adresă titular") and c.new_value:
        new_holder = party_name(c.new_value)
        holder_ev = {"holder": new_holder, "holder_address": c.new_value, "prio": 2,
                     "holder_before": (c.old_value or "").strip()}
        detail = f"titular nou: {new_holder}" + (f" (anterior: {party_name(c.old_value)})" if c.old_value else "")
    elif c.kind == "Cesiune parțială" and c.new_value:
        detail = f"cesiune parțială către {party_name(c.new_value)}"
    elif c.kind == "representation" and c.new_value:
        detail = f"„{c.old_value}” → „{c.new_value}”"
        holder_ev["name"] = c.new_value
        holder_ev["name_before"] = c.old_value or ""
        if norm(c.new_value) != norm(m.name):
            m.name, m.name_norm = c.new_value, norm(c.new_value)
    elif c.kind == "renewal":
        dl = _DATE_LIKE.match(c.representative or "")
        if dl:
            # Coloane decalate în lista de reînnoiri (REFLEKTOR TV): în locul mandatarului e data de la
            # care curge reînnoirea = vechea expirare → noua expirare e cu 10 ani mai târziu.
            iso = _renewal_from(c.representative, m.expiry_date)
            if iso and not c.expiry:
                c.expiry = iso
            c.representative = ""
        detail = f"valabilă până la {c.expiry[8:10]}.{c.expiry[5:7]}.{c.expiry[:4]}" if c.expiry else ""
        if c.new_value:      # titularul la data reînnoirii (doar numele)
            holder_ev = {"holder": c.new_value.strip(), "holder_address": "", "prio": 0}
        rep = (c.representative or "").strip()
        if rep:
            # Mandatarul de la reînnoire — adesea înscris după depunere (cererea fusese fără reprezentant).
            holder_ev["representative"] = rep
            last_doc = max((e.get("date") or "" for e in (m.events or []) if e.get("representative")), default="")
            if not m.representative or (norm(rep) != norm(m.representative) and c.bulletin_date >= last_doc):
                m.representative, m.rep_norm = rep, norm(rep)
                m.representative_address = rep
    elif c.kind == "license":
        detail = c.new_value[:200]
    elif c.kind == "limitation":
        before = list(m.classes or [])
        detail = _apply_limitation(m, c)
        holder_ev["classes_before"], holder_ev["classes"] = before, list(m.classes or [])
    elif c.kind in ("radiated", "withdrawn") and c.bulletin_date >= (m.status_date or ""):
        m.status, m.status_date = ("Radiată" if c.kind == "radiated" else "Retrasă"), c.bulletin_date
    ev = {"date": c.bulletin_date, "bopi": c.label, "chapter": label}
    if detail:
        ev["detail"] = detail
    if c.kind == "renewal" and c.expiry:
        ev["expiry"] = c.expiry
    if c.kind == "renewal" and getattr(c, "renewal_no", 0):
        ev["renewal_no"] = c.renewal_no
    ev.update(holder_ev)
    _add_event(m, ev)
    _recompute_holder(m)
    _current_rep(m)
    m.expiry_date = expiry_of(m)
    m.updated_at = datetime.utcnow()
    c.applied = True


def _renewal_stub(db, c: MarkChange) -> Optional[Mark]:
    """O marcă reînnoită care nu e (încă) în bază — înregistrată înainte de arhiva disponibilă.
    O păstrăm după nr. de marcă, cu titularul, clasele și noua expirare; denumirea lipsește
    din listele de reînnoiri. Când apare marca originală, se unesc (vezi _merge_stub)."""
    if not c.reg_number or not c.expiry or c.expiry < date.today().isoformat():
        return None
    key = f"R{c.reg_number}"
    m = db.get(Mark, key)
    if m is None:
        classes = [int(x) for x in re.findall(r"\d{1,2}", c.old_value or "") if 1 <= int(x) <= 45]
        m = Mark(app_number=key, reg_number=c.reg_number, status="Înregistrată", status_date=c.bulletin_date,
                 holder=c.new_value, holder_norm=norm(c.new_value), holder_address=c.new_value,
                 classes=classes, goods={}, events=[], mark_type="")
        db.add(m)
        db.flush()
    if not m.name:
        # Denumirea dintr-un tabel de modificări (transfer, adresă, licență…) citit anterior.
        prev = db.query(MarkChange).filter(MarkChange.reg_number == c.reg_number, MarkChange.name != "")\
            .order_by(MarkChange.bulletin_date.desc()).first()
        if prev is not None:
            _name_stub(m, prev.name, prev.app_number, prev.label, prev.bulletin_date)
    return m


def _name_stub(m: Mark, name: str, app: str, label: str, bdate: str) -> None:
    m.name, m.name_norm = name, norm(name)
    m.mark_type = "Combinată" if m.has_image else "Verbală"
    detail = f"nr. depozit {display_app(app)}" if app else ""
    ev = {"date": bdate, "bopi": label, "chapter": "Denumire preluată din tabelele BOPI"}
    if detail:
        ev["detail"] = detail
        ev["app"] = app                      # nr. de depozit original (M…)
    _add_event(m, ev)
    _stub_filing_date(m)


def _stub_filing_date(m: Mark) -> None:
    """Data de depozit a unei mărci reînnoite vechi, din nr. de depozit (anul) și expirare (ziua, luna):
    protecția curge 10 ani de la depozit (Legea 84/1998), deci expirarea = depozit + 10·n ani.
    Doar dacă diferența de ani e un multiplu pozitiv de 10; altfel rămâne necompletată."""
    if m.filing_date or not m.app_number.startswith("R") or not m.expiry_date:
        return
    app = next((e.get("app") or e.get("detail", "") for e in reversed(m.events or [])
                if e.get("app") or e.get("chapter") == "Denumire preluată din tabelele BOPI"), "")
    mm = re.search(r"M\s*(\d{4})\s*\d{4,6}", app or "")
    if not mm:
        return
    y, ey = int(mm.group(1)), int(m.expiry_date[:4])
    if ey > y and (ey - y) % 10 == 0:
        try:
            m.filing_date = date(y, int(m.expiry_date[5:7]), int(m.expiry_date[8:10])).isoformat()
        except ValueError:
            m.filing_date = date(y, int(m.expiry_date[5:7]), 28).isoformat()


_SPACED = re.compile(r"^(?:\S ){4,}")      # nume tipărit cu litere spațiate: „C A L U S C H I …”
_DATE_LIKE = re.compile(r"^\s*\d{1,2}[./]\d{1,2}[./]\d{2,4}\s*$")


def _renewal_from(d: str, expiry: str) -> str:
    """„17/01/2022” cu expirarea curentă 2022-01-17 → 2032-01-17 (altfel „”)."""
    p = re.findall(r"\d+", d or "")
    if len(p) != 3 or len(p[2]) != 4:
        return ""
    iso = f"{p[2]}-{int(p[1]):02d}-{int(p[0]):02d}"
    return f"{int(p[2]) + 10}{iso[4:]}" if iso == (expiry or "")[:10] else ""


def _current_rep(m: Mark) -> None:
    """Reprezentantul actual = cel din cel mai recent document BOPI care numește unul (cerere,
    înregistrare, reînnoire). Ex. Beauty Mania: fără reprezentant la înregistrare (2012), reînnoită
    în 2021 prin Cabinetul Cătălin Neagu."""
    evs = [e for e in (m.events or []) if (e.get("representative") or "").strip()
           and not _DATE_LIKE.match(e["representative"]) and (e.get("bopi") or "").startswith(("BOPI", "Cereri"))]
    if not evs:
        return
    last = max(evs, key=lambda e: e.get("date") or "")
    cur = norm(m.representative)
    cur_date = max((e.get("date") or "" for e in evs if norm(e["representative"]) == cur), default="")
    if not cur or ((last.get("date") or "") > cur_date and norm(last["representative"]) != cur):
        m.representative = last["representative"].strip()
        m.rep_norm = norm(m.representative)
        m.representative_address = m.representative


def _merge_stub(db, m: Mark) -> None:
    """Marca originală a apărut (arhivă) — preia reînnoirile păstrate pe nr. de marcă."""
    if not m.reg_number:
        return
    stub = db.get(Mark, f"R{m.reg_number.lstrip('0')}")
    if stub is None or stub is m:
        return
    for ev in stub.events or []:
        if ev not in (m.events or []):
            m.events = sorted((m.events or []) + [ev], key=lambda e: e["date"])
    if not m.classes and stub.classes:
        m.classes = stub.classes
    # Denumirea / logo-ul aduse din TMview pe marca reînnoită rămân, dacă originalul nu le are.
    if not m.name and stub.name:
        m.name, m.name_norm = stub.name, norm(stub.name)
    img = db.get(MarkImage, stub.app_number)
    if img is not None:
        if not m.has_image:
            db.merge(MarkImage(app_number=m.app_number, data=img.data, content_type=img.content_type))
            m.has_image = True
        db.delete(img)
    m.mark_type = ("Combinată" if m.has_image and m.name else
                   "Figurativă" if m.has_image else "Verbală")
    _current_rep(m)                      # reprezentantul de la reînnoire (pe marca reînnoită)
    db.delete(stub)


def _process_changes(db, path: str, src: Dict) -> int:
    n = 0
    bdate = src["date"].isoformat()
    # Reprocesare fără dubluri. Două fișiere cu aceeași etichetă (BOPI 01/2004: buletinul + anexa de
    # legislație) — se șterg rândurile vechi doar dacă fișierul acesta dăduse rânduri.
    prev = db.get(SourceFile, src["url"])
    if prev is not None and prev.marks:
        db.query(MarkChange).filter(MarkChange.label == src["label"], MarkChange.bulletin_date == bdate)\
            .delete(synchronize_session=False)
    for r in map(fix_record, parse_changes(path)):
        if r["kind"] == "limitation":
            import json as _json
            r["old"] = _json.dumps({"obs": r.get("obs", {}), "deleted": r.get("deleted", [])}, ensure_ascii=False)
            r["new"] = _json.dumps(r.get("goods", {}), ensure_ascii=False)
        c = MarkChange(kind=r["kind"], app_number=r.get("app_number", ""), reg_number=r.get("reg_number", ""),
                       old_value=r.get("old", ""), new_value=r.get("new", ""), expiry=r.get("expiry", ""),
                       title=r.get("title", ""), bulletin_date=bdate, label=src["label"],
                       name=(r.get("name") or "").strip(), representative=(r.get("rep") or "").strip(),
                       renewal_no=r.get("renewal_no") or 0)
        db.add(c)
        m = db.get(Mark, c.app_number) if c.app_number else None
        if m is None and c.reg_number:
            m = db.query(Mark).filter(Mark.reg_number == c.reg_number).first()
        if m is None and c.kind == "renewal":
            m = _renewal_stub(db, c)
        if m is not None:
            _apply_change(db, m, c)
            if m.app_number.startswith("R"):
                # Modificările publicate înainte de reînnoire (inclusiv în același buletin) — în așteptare.
                db.flush()
                _apply_pending(db, m)
            _stub_filing_date(m)
        if c.name and c.reg_number:
            # Marca reînnoită veche (R<nr.>), fără denumire: o preia din tabel.
            stub = db.get(Mark, f"R{c.reg_number}")
            if stub is not None and not stub.name:
                _name_stub(stub, c.name, c.app_number, c.label, c.bulletin_date)
        n += 1
        if n % 200 == 0:
            db.commit()
    return n


def expiry_of(m: Mark) -> str:
    """Protecția durează 10 ani de la data depozitului (Legea 84/1998, art. 39); o reînnoire
    publicată în BOPI o prelungește."""
    renewals = [e["expiry"] for e in (m.events or []) if e.get("expiry")]
    if renewals:
        return max(renewals)
    if m.status != "Înregistrată" or not m.filing_date:
        return ""
    exp = _add_years(m.filing_date, 10)
    # Data depozitului mai veche cu peste 10 ani decât înregistrarea: marcă UE transformată în marcă
    # națională (OSIM tipărește depozitul mărcii UE) — termenul curge în continuare din 10 în 10 ani.
    while m.reg_date and exp <= m.reg_date:
        exp = _add_years(exp, 10)
    return exp


# ── Procesarea unui PDF ─────────────────────────────────────────────────────────

def _download(url: str) -> Optional[str]:
    url = url.split("#", 1)[0]
    r = requests.get(url, headers=UA, timeout=600, stream=True)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    fd, path = tempfile.mkstemp(suffix=".pdf")
    with os.fdopen(fd, "wb") as f:
        for chunk in r.iter_content(1 << 16):
            f.write(chunk)
    with open(path, "rb") as f:
        if f.read(5) != b"%PDF-":
            os.remove(path)
            return None
    return path


def process_source(src: Dict) -> int:
    path = _download(src["url"])
    db = SessionLocal()
    try:
        if not path:
            # Zilele fără buletin (sărbători) rămân „missing”; cele recente se reîncearcă.
            if src["date"] < date.today() - timedelta(days=7):
                db.merge(SourceFile(url=src["url"], kind=src["kind"], label=src["label"],
                                    bulletin_date=src["date"].isoformat(), status="missing",
                                    processed_at=datetime.utcnow()))
                db.commit()
            return 0
        n = 0
        if src["kind"] == "changes":
            n = _process_changes(db, path, src)
        else:
            have = {a for (a,) in db.query(Mark.app_number).filter(Mark.has_image == True)}  # noqa: E712
            for chapter, rec in parse_pdf(path, src["kind"], have_image=have):
                _upsert(db, chapter, rec, src)
                n += 1
                if n % 200 == 0:
                    db.commit()
        # Un buletin de mărci din care nu s-a citit nimic (fonturi fără tabel de caractere — „(cid:2)…”,
        # ca BOPI 10/2017–04/2019) nu e „citit”: rămâne vizibil în /api/coverage, iar mărcile vin din TMview.
        status = "unreadable" if n == 0 and src["kind"] in ("monthly", "daily", "admise") else "ok"
        if status == "unreadable":
            print(f"[INGEST] {src['label']}: 0 mărci citite — buletin necitibil")
        db.merge(SourceFile(url=src["url"], kind=src["kind"], label=src["label"],
                            bulletin_date=src["date"].isoformat(), status=status, marks=n, error="",
                            processed_at=datetime.utcnow()))
        db.commit()
        return n
    finally:
        db.close()
        if path and os.path.exists(path):
            os.remove(path)


def run_ingest(limit: Optional[int] = None) -> None:
    """Procesează toate sursele încă neprocesate (în ordine cronologică)."""
    if not _lock.acquire(blocking=False):
        return
    try:
        job.update(running=True, error="", done=0, marks=0, started_at=datetime.utcnow().isoformat() + "Z",
                   finished_at=None)
        db = SessionLocal()
        try:
            done = {u for (u,) in db.query(SourceFile.url).filter(SourceFile.status.in_(("ok", "missing", "unreadable")))}
        finally:
            db.close()
        todo = [s for s in list_sources() if s["url"] not in done]
        if limit:
            todo = todo[:limit]
        job["total"] = len(todo)
        for s in todo:
            job["current"] = s["label"]
            try:
                job["marks"] += process_source(s)
            except Exception as e:
                traceback.print_exc()
                db = SessionLocal()
                try:
                    db.merge(SourceFile(url=s["url"], kind=s["kind"], label=s["label"],
                                        bulletin_date=s["date"].isoformat(), status="error",
                                        error=str(e)[:500], processed_at=datetime.utcnow()))
                    db.commit()
                finally:
                    db.close()
            job["done"] += 1
    except Exception as e:
        traceback.print_exc()
        job["error"] = str(e)
    finally:
        job.update(running=False, current="", finished_at=datetime.utcnow().isoformat() + "Z")
        _lock.release()
    try:
        enrich_renewed()
        enrich_logos()
    except Exception:
        traceback.print_exc()


def start_background(limit: Optional[int] = None) -> bool:
    if job["running"]:
        return False
    threading.Thread(target=run_ingest, kwargs={"limit": limit}, daemon=True).start()
    return True


# ── Denumirile mărcilor reînnoite înregistrate înainte de arhivă (TMview) ─────────

def _fetch_logo(db, m: Mark, st13: str) -> Optional[bool]:
    """Logo-ul din TMview, prin aplicația de monitorizare (TMview blochează cererile directe).
    True = salvat; False = TMview spune clar că marca n-are logo; None = nu s-a putut afla (blocaj)."""
    try:
        r = requests.get(f"{MONITOR_API}/api/tm-image", params={"st13": st13}, timeout=90)
    except Exception:
        return None
    if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image"):
        return None
    # 1458 octeți = imaginea-substitut TMview pentru mărcile fără logo.
    if len(r.content) <= 1600:
        return False
    try:
        import io
        from PIL import Image
        pil = Image.open(io.BytesIO(r.content)).convert("RGB")
        pil.thumbnail((320, 320))
        buf = io.BytesIO()
        pil.save(buf, "WEBP", quality=80)
        data, ct = buf.getvalue(), "image/webp"
    except Exception:
        data, ct = r.content, r.headers["content-type"]
    db.merge(MarkImage(app_number=m.app_number, data=data, content_type=ct))
    m.has_image = True
    m.mark_type = "Combinată" if m.name else "Figurativă"
    return True


# ── Logo-uri originale (TMview) ───────────────────────────────────────────────────
# Siglele decupate din PDF-urile BOPI au peste ele modelul de fundal al paginii. Originalul îl luăm din
# TMview, într-un tabel separat: (1) la cerere, când cineva deschide marca; (2) treptat, pentru toate,
# doar după ce încărcarea buletinelor s-a terminat — ca să nu încetinim citirea și să nu încărcăm TMview.
hq_job: Dict = {"running": False, "done": 0, "found": 0, "last": None}
_hq_pending: set = set()
_hq_lock = threading.Lock()


def _st13_of(m: Mark) -> str:
    if re.fullmatch(r"M\d{8,10}", m.app_number or ""):
        return "RO50000" + m.app_number
    if (m.app_number or "").isdigit():                 # marcă veche, depozit dinainte de 2001
        return "RO50000" + m.app_number.zfill(10)
    return _stub_st13(m)


def fetch_logo_hq(app: str) -> str:
    """Logo-ul original al unei mărci în mark_images_hq; întoarce starea (ok / none / fail)."""
    from db import MarkImageHQ
    db = SessionLocal()
    try:
        m = db.get(Mark, app)
        st13 = _st13_of(m) if m else ""
        if not st13:
            st, data, ct = "none", None, ""
        else:
            try:
                r = requests.get(f"{MONITOR_API}/api/tm-image", params={"st13": st13}, timeout=60)
            except Exception:
                r = None
            if r is None or r.status_code >= 500:
                st, data, ct = "fail", None, ""
            elif r.status_code != 200 or not r.headers.get("content-type", "").startswith("image") or len(r.content) <= 1600:
                st, data, ct = "none", None, ""             # 1458 octeți = substitutul TMview „fără logo”
            else:
                st, data, ct = "ok", r.content, r.headers["content-type"]
                try:
                    import io
                    from PIL import Image
                    pil = Image.open(io.BytesIO(r.content))
                    pil = pil.convert("RGBA" if pil.mode in ("RGBA", "LA", "P") else "RGB")
                    pil.thumbnail((800, 800))
                    buf = io.BytesIO()
                    pil.save(buf, "WEBP", quality=88)
                    data, ct = buf.getvalue(), "image/webp"
                except Exception:
                    pass
        db.merge(MarkImageHQ(app_number=app, data=data, content_type=ct or "image/webp", status=st,
                             fetched_at=datetime.utcnow()))
        db.commit()
        return st
    finally:
        db.close()


def request_logo_hq(app: str) -> None:
    """La deschiderea unei mărci: logo-ul original se aduce în fundal (o singură cerere odată)."""
    if _tmview_paused():
        return
    with _hq_lock:
        if app in _hq_pending or len(_hq_pending) > 20:
            return
        _hq_pending.add(app)

    def run():
        try:
            fetch_logo_hq(app)
        except Exception as e:
            print(f"[LOGO-HQ] {app}: {type(e).__name__}: {e}")
        finally:
            with _hq_lock:
                _hq_pending.discard(app)
    threading.Thread(target=run, daemon=True).start()


def enrich_logos_hq(limit: int = 150) -> None:
    """Treptat, toate siglele — doar după terminarea încărcării buletinelor."""
    import time as _t
    from db import MarkImageHQ
    if hq_job["running"] or job["running"] or _tmview_paused() or _status_backlog():
        return
    # Prioritatea stabilită cu utilizatorul: întâi datele mărcilor (produse, date, stări, depozite),
    # apoi siglele — cât timp mai sunt fișe TMview de completat, siglele așteaptă (cu excepția celor
    # cerute la deschiderea unei mărci).
    db = SessionLocal()
    try:
        from sqlalchemy import or_
        pending = db.query(Mark.app_number).filter(
            or_(Mark.app_number.like("R%"), Mark.tmview_checked.like("%|gsneed%"), Mark.tmview_checked.like("%|needfix%")),
            or_(Mark.tmview_checked.is_(None), ~Mark.tmview_checked.like("%|gs3%")),
            or_(Mark.tmview_checked.is_(None), ~Mark.tmview_checked.like("%|gsf|gsf|gsf%"))).first()
    finally:
        db.close()
    if pending is not None:
        return
    hq_job.update(running=True, done=0, found=0)
    try:
        retry = datetime.utcnow() - timedelta(days=30)
        db = SessionLocal()
        try:
            done = db.query(MarkImageHQ.app_number).filter(
                (MarkImageHQ.status != "fail") | (MarkImageHQ.fetched_at > retry))
            todo = [a for (a,) in db.query(Mark.app_number).filter(
                Mark.has_image == True, ~Mark.app_number.in_(done)).limit(limit)]  # noqa: E712
        finally:
            db.close()
        fails = 0
        for app in todo:
            st = fetch_logo_hq(app)
            hq_job["done"] += 1
            hq_job["found"] += st == "ok"
            fails = fails + 1 if st == "fail" else 0
            if fails >= 10:
                _tmview_backoff()
                break
            _t.sleep(2)
    finally:
        hq_job.update(running=False, last=datetime.utcnow().isoformat() + "Z")


def enrich_logos(limit: int = 300) -> int:
    """Logo-urile mărcilor reînnoite vechi („R…”): BOPI nu le are, iar fără logo tipul era dedus
    greșit „Verbală” (ELECTRA 3R29570). „|img” se pune doar după un răspuns clar de la TMview."""
    import time as _t
    if _tmview_paused() or _status_backlog():
        return 0
    db = SessionLocal()
    n = unknown = 0
    try:
        q = db.query(Mark).filter(Mark.app_number.like("R%"), Mark.has_image == False,  # noqa: E712
                                  Mark.tmview_checked.isnot(None), Mark.tmview_checked != "",
                                  ~Mark.tmview_checked.like("%|img%")).limit(limit)
        for m in q.all():
            ev = next((e for e in (m.events or []) if e.get("bopi") == "TMview"), None)
            st13 = (ev or {}).get("st13") or _stub_st13(m)
            if not st13 and ev:
                dep = re.sub(r"\D", "", ev.get("detail", ""))
                st13 = f"RO50000000{dep.zfill(7)}" if dep else ""
            res = _fetch_logo(db, m, st13) if st13 else False
            if res is None:
                unknown += 1
                if unknown >= 10:
                    _tmview_backoff()
                    break
                continue
            unknown = 0
            n += bool(res)
            m.tmview_checked = (m.tmview_checked or "") + "|img"
            db.commit()
            _t.sleep(1)
    finally:
        db.close()
    return n


def _stub_st13(m: Mark) -> str:
    """ST13-ul TMview al unei mărci reînnoite vechi: din căutarea TMview sau din nr. de depozit
    preluat din tabelele BOPI (RO50000 + M201307749)."""
    if re.fullmatch(r"M\d{8,10}", m.app_number or ""):
        return "RO50000" + m.app_number
    if (m.app_number or "").isdigit():                 # marcă veche, depozit dinainte de 2001
        return "RO50000" + m.app_number.zfill(10)
    for e in reversed(m.events or []):
        if e.get("st13"):
            return e["st13"]
        app = re.sub(r"\s+", "", e.get("app") or "")
        if re.fullmatch(r"M\d{8,10}", app):
            return "RO50000" + app
    return ""


goods_job: Dict = {"running": False, "done": 0, "found": 0, "last": None}
# Când TMview blochează serverul aplicației de monitorizare (Imperva), ProWatch face o pauză ca să nu
# afecteze căutările ProSearch / ProMonitor (pauza se pune la primele refuzuri, vezi _tmview_backoff).
tmview_pause = {"until": datetime.utcnow()}


_promon = {"at": None, "running": False}


def _promonitor_running() -> bool:
    """ProMonitor rulează acum monitorizarea zilnică (refresh)? Răspuns ținut 60 s."""
    now = datetime.utcnow()
    if _promon["at"] and now - _promon["at"] < timedelta(seconds=60):
        return _promon["running"]
    try:
        r = requests.get(f"{MONITOR_API}/api/monitor/daily/status", timeout=10)
        _promon["running"] = bool(r.ok and r.json().get("running"))
    except Exception:
        _promon["running"] = False
    _promon["at"] = now
    return _promon["running"]


def _tmview_paused() -> bool:
    # 01.12.2026 (cerere user): în loc de fereastra fixă 15:00–15:30, completările ProWatch stau pe loc
    # doar cât timp ProMonitor rulează efectiv monitorizarea zilnică (refresh manual sau automat).
    if datetime.utcnow() < tmview_pause["until"]:
        return True
    return _promonitor_running()


_backlog = {"at": None, "n": 0}


def _status_backlog() -> int:
    """Cererile din arhivă (depozit până în 2021) încă neverificate în TMview: cât timp sunt, starea lor
    (înregistrată / respinsă / retrasă) are prioritate — produsele, siglele și seria veche așteaptă."""
    from sqlalchemy import func as _f
    now = datetime.utcnow()
    if _backlog["at"] and now - _backlog["at"] < timedelta(minutes=10):
        return _backlog["n"]
    db = SessionLocal()
    try:
        n = db.query(_f.count(Mark.app_number)).filter(
            Mark.status.in_(["Cerere publicată", "Admisă la înregistrare"]), Mark.app_number.like("M%"),
            _f.substr(Mark.app_number, 2, 4) <= "2021",
            Mark.tm_status_checked.is_(None) | (Mark.tm_status_checked == "")).scalar() or 0
    finally:
        db.close()
    _backlog.update(at=now, n=n)
    return n


_missing: Dict = {"at": None, "v": True}


def _missing_pending() -> bool:
    """Încă se aduc mărci lipsă (golurile din numerotarea recentă, seria veche după nr. de depozit)?
    Cererea userului (15.11): starea cererilor din arhivă se verifică abia după aceea."""
    now = datetime.utcnow()
    if _missing["at"] and now - _missing["at"] < timedelta(minutes=10):
        return _missing["v"]
    db = SessionLocal()
    try:
        cur = db.get(SourceFile, GAP_CURSOR)
        after = int(cur.label) if cur and (cur.label or "").isdigit() else GAP_FROM
        old = db.get(SourceFile, OLD_CURSOR)
        start = int(old.label) if old and (old.label or "").isdigit() else 1
    finally:
        db.close()
    v = start <= OLD_END or bool(_reg_gaps(after))
    _missing.update(at=now, v=v)
    return v


_oldwork: Dict = {"at": None, "v": True}


def _status_first_left(db) -> int:
    """Cererile publicate / admise (M…) a căror stare din TMview n-a fost verificată niciodată."""
    return db.query(Mark.app_number).filter(
        Mark.status.in_(["Cerere publicată", "Admisă la înregistrare"]), Mark.app_number.like("M%"),
        Mark.tm_status_checked.is_(None)).count()


def _old_work_pending() -> bool:
    """Ordinea fixată de user (26.11.2026): 1) verificarea mărcilor expirate din tabelul „urmează să
    expire”, 2) starea cererilor 2010–2021 (prima verificare a tuturor), 3) abia apoi fișele scheletice.
    Adevărat cât timp enrich_status trebuie să aștepte: în etapa 1 și în etapa 3."""
    now = datetime.utcnow()
    if _oldwork["at"] and now - _oldwork["at"] < timedelta(minutes=10):
        return _oldwork["v"]
    if exp_job.get("left") == 0:
        db = SessionLocal()
        try:
            first = _status_first_left(db)
            status_job["first_pass_left"] = first
            # Starea cererilor terminată → fișele scheletice au TMview pentru ele, fără reverificări între timp.
            v = first == 0 and db.query(Mark.app_number).filter(Mark.tmview_checked.like("%|skel%")).first() is not None
        finally:
            db.close()
    else:
        v = True
    _oldwork.update(at=now, v=v)
    return v


def _status_phase_pending() -> bool:
    """Etapa 2 (starea cererilor) încă în curs — fișele scheletice așteaptă."""
    db = SessionLocal()
    try:
        first = _status_first_left(db)
    finally:
        db.close()
    status_job["first_pass_left"] = first
    return first > 0


def _weekend() -> bool:
    """Ritmul dublu de weekend e oprit (28.11.2026, cererea userului): TMview/Imperva bloca serverul des
    (412 erori de conexiune într-o seară), iar verificarea mergea mai încet decât în ritm normal."""
    return False


def _tmview_backoff(hours: float = 0.25) -> None:
    tmview_pause["until"] = datetime.utcnow() + timedelta(hours=hours)
    print(f"[TMVIEW] pauză până la {tmview_pause['until']:%H:%M} UTC")
TM_FEATURE = {"Word": "Verbală", "Figurative": "Figurativă", "Combined": "Combinată", "Shape": "Tridimensională",
              "3-D": "Tridimensională", "Sound": "Sonoră", "Colour": "Culoare", "Position": "Poziție",
              "Pattern": "Model", "Motion": "Mișcare", "Multimedia": "Multimedia", "Hologram": "Hologramă",
              "Other": "Alt tip"}


# Starea curentă din TMview a cererilor în curs — BOPI nu publică opozițiile și contestațiile.
status_job: Dict = {"running": False, "done": 0, "found": 0, "last": None, "codes": {}, "fail": {}}
_status_failed: Dict[str, datetime] = {}


def tm_status_ro(code: str) -> str:
    """Starea TMview tradusă — doar stările pe care BOPI nu le dă (opoziție, contestație…)."""
    c = (code or "").lower()
    if "oppos" in c:
        return "În opoziție"
    if "appeal" in c:
        return "În contestație"
    if "withdraw" in c:
        return "Retrasă"
    if "refus" in c or "reject" in c:
        return "Respinsă"
    if "examin" in c:
        return "În examinare"
    if any(k in c for k in ("ended", "expired", "cancel", "surrender", "lapsed")):
        return "Cerere încetată (neînregistrată)"     # ex. EcoWay, M 2010 08636 — TMview „Ended”
    return ""


# Mărci înregistrate pe care TMview le dă încetate (anulare, decădere, renunțare…) fără ca BOPI să fi
# publicat radierea — de ex. M 2008 10256: „Registration cancelled” la 28.12.2022.
TM_ENDED = (("cancel", "Anulată"), ("invalid", "Anulată"), ("revo", "Decăzută"), ("surrender", "Renunțare"),
            ("expired", "Expirată"), ("ended", "Încetată"))


def tm_ended_ro(code: str) -> str:
    c = (code or "").lower()
    return next((ro for k, ro in TM_ENDED if k in c), "")


def _set_tm_status(m: Mark, d: Dict) -> None:
    m.tm_status = d.get("markCurrentStatusCode") or ""
    m.tm_status_date = (d.get("markCurrentStatusDate") or "")[:10]
    m.tm_status_checked = date.today().isoformat()


def refresh_status(app: str) -> None:
    """La deschiderea unei mărci: fișa TMview (stare, produse, date) se reaplică în fundal."""
    if _tmview_paused():
        return
    with _hq_lock:
        key = "st:" + app
        if key in _hq_pending or len(_hq_pending) > 20:
            return
        _hq_pending.add(key)

    def run():
        try:
            st13 = "RO50000" + (app.zfill(10) if app.isdigit() else app)
            if app.startswith("R"):
                db0 = SessionLocal()
                try:
                    m0 = db0.get(Mark, app)
                    st13 = _stub_st13(m0) if m0 else ""
                finally:
                    db0.close()
                if not st13:
                    return
            r = requests.get(f"{MONITOR_API}/api/tm-detail", params={"st13": st13}, timeout=60)
            d = r.json() if r.status_code == 200 else None
            if isinstance(d, dict) and d and "error" not in d:
                db = SessionLocal()
                try:
                    m = db.get(Mark, app)
                    if m is not None:
                        tc = m.tmview_checked or ""
                        if any(k in tc for k in ("|skel", "|skx", "|skn")) and d.get("applicationNumber"):
                            # Fișă scheletică deschisă pe site: o completăm acum (scoate și „fișa completă urmează”).
                            _finish_skel(m, d, app, db)
                            tc = m.tmview_checked or ""
                        _apply_detail(m, d, app, tc, db)      # toată fișa, nu doar starea
                        _set_tm_status(m, d)
                        _registered_from_tmview(m, d)
                        if "|gs3" not in tc:
                            m.tmview_checked = tc[:-4] + "|gs3|img" if tc.endswith("|img") else tc + "|gs3"
                        db.commit()
                        if not m.name and re.fullmatch(r"M\d{9}|\d{6}", app):
                            # Fișa TMview n-are denumirea: o luăm din căutare acum, nu la rândul ei în _fill_names.
                            name = ((_old_lookup([app]).get(app) or {}).get("tmName") or "").strip()
                            if name:
                                m.name, m.name_norm = name, norm(name)
                                if m.mark_type in ("", None, "Figurativă"):
                                    m.mark_type = "Combinată" if m.has_image else "Verbală"
                                m.tmview_checked = (m.tmview_checked or "") + "|nm"
                                db.commit()
                finally:
                    db.close()
        except Exception as e:
            print(f"[STATUS] {app}: {type(e).__name__}: {e}")
        finally:
            with _hq_lock:
                _hq_pending.discard("st:" + app)
    threading.Thread(target=run, daemon=True).start()


def enrich_status(limit: int = 150) -> None:
    """Pentru cererile publicate / admise: starea din fișa TMview, reverificată săptămânal."""
    import time as _t
    if status_job["running"] or _tmview_paused():
        return
    if _missing_pending():
        return                                    # întâi toate mărcile lipsă, apoi starea cererilor
    if _old_work_pending():
        return                                    # mărcile expirate întâi; fișele scheletice după (26.11)
    for _ in range(40):                           # golurile / denumirile din TMview termină întâi
        if not old_job["running"]:
            break
        _t.sleep(15)
    status_job.update(running=True, done=0, found=0, fail={})
    try:
        week = (date.today() - timedelta(days=7)).isoformat()
        db = SessionLocal()
        try:
            # Cererile din arhiva 2010–2021 (mai vechi de 3 ani): starea finală se verifică o dată, apoi la
            # 6 luni — doar cererile recente, săptămânal (TMview nu se încarcă inutil).
            old = (date.today() - timedelta(days=3 * 365)).isoformat()
            half = (date.today() - timedelta(days=180)).isoformat()
            todo = [m.app_number for m in db.query(Mark).filter(
                Mark.status.in_(["Cerere publicată", "Admisă la înregistrare"]), Mark.app_number.like("M%"),
                Mark.tm_status_checked.is_(None) | (Mark.tm_status_checked < week),
                Mark.tm_status_checked.is_(None) | (Mark.publication_date >= old) |
                (Mark.tm_status_checked < half)).order_by(
                Mark.tm_status_checked.asc().nullsfirst(), Mark.publication_date.asc()).limit(limit * 2)]
            # Cererile la care TMview n-a răspuns (timeout) trec la coadă câteva ore — altfel aceleași
            # 10 cereri rămân în capul listei și fiecare rulare se oprește pe ele.
            cut = datetime.utcnow() - timedelta(hours=6)
            todo = [a for a in todo if _status_failed.get(a, cut) <= cut][:limit]
            if len(todo) < limit:
                # Apoi mărcile înregistrate (anulări / decăderi nepublicate în BOPI) — reverificate lunar.
                month = (date.today() - timedelta(days=30)).isoformat()
                todo += [m.app_number for m in db.query(Mark).filter(
                    Mark.status == "Înregistrată", Mark.app_number.like("M%"),
                    Mark.tm_status_checked.is_(None) | (Mark.tm_status_checked < month)).order_by(
                    Mark.tm_status_checked.asc().nullsfirst()).limit(limit - len(todo))]
        finally:
            db.close()
        fails = 0
        for app in todo:
            d = None
            try:
                r = requests.get(f"{MONITOR_API}/api/tm-detail", params={"st13": "RO50000" + app}, timeout=120)
                d = r.json() if r.status_code == 200 else None
            except Exception as e:
                print(f"[STATUS] {app}: {type(e).__name__}")
                d = {"error": type(e).__name__}
            if not isinstance(d, dict) or "error" in d or not d:
                why = str(d.get("error", "gol"))[:60] if isinstance(d, dict) else f"HTTP {r.status_code}"
                status_job["fail"][why] = status_job["fail"].get(why, 0) + 1
                _status_failed[app] = datetime.utcnow()
                fails += 1
                if fails >= 10:
                    print("[STATUS] TMview nu răspunde — pauză")
                    _tmview_backoff()
                    break
                _t.sleep(3)
                continue
            fails = 0
            code = d.get("markCurrentStatusCode") or ""
            status_job["codes"][code] = status_job["codes"].get(code, 0) + 1
            db = SessionLocal()
            try:
                m = db.get(Mark, app)
                if m is not None:
                    tc = m.tmview_checked or ""
                    _apply_detail(m, d, app, tc, db)      # aceeași fișă: produse complete, data exactă a înregistrării
                    _set_tm_status(m, d)
                    _registered_from_tmview(m, d)
                    if "|gs3" not in tc:
                        m.tmview_checked = tc[:-4] + "|gs3|img" if tc.endswith("|img") else tc + "|gs3"
                    db.commit()
                    status_job["found"] += bool(tm_status_ro(code))
            finally:
                db.close()
            status_job["done"] += 1
            status_job["total"] = status_job.get("total", 0) + 1     # de la pornirea serverului
            _t.sleep(1)
    finally:
        status_job.update(running=False, last=datetime.utcnow().isoformat() + "Z")


def _registered_from_tmview(m: Mark, d: Dict) -> None:
    """Cerere din arhivă pe care TMview o dă înregistrată (înregistrarea nepublicată în buletinele citite,
    ex. M 2010 08424 → 113255): devine marcă înregistrată, cu nr. și expirarea din TMview."""
    code = (d.get("markCurrentStatusCode") or "").lower()
    if not code.startswith("regist") or m.status not in ("Cerere publicată", "Admisă la înregistrare"):
        return
    reg = str(d.get("registrationNumber") or "").strip().lstrip("0")
    m.status = "Înregistrată"
    if reg.isdigit() and not m.reg_number:
        m.reg_number = reg
    exp = (d.get("expiryDate") or "")[:10]
    m.expiry_date = exp if exp[:4].isdigit() else (m.expiry_date or expiry_of(m))
    m.events = (m.events or []) + [{"date": date.today().isoformat(), "bopi": "TMview",
        "chapter": "Înregistrare confirmată din TMview",
        "detail": (f"nr. marcă {m.reg_number} · " if m.reg_number else "") + "înregistrarea nu apare în buletinele OSIM citite"}]


_VOCAB = {"at": 0.0, "v": None, "busy": False}


def _goods_vocab():
    """Vocabularul listelor de produse din bază (pentru „vânză ri” → „vânzări” și în textul din TMview),
    refăcut o dată pe zi, în fundal; până e gata, curățarea merge fără lipirea cuvintelor rupte."""
    import threading
    import time as _t
    if not _VOCAB["busy"] and _t.time() - _VOCAB["at"] > 86400:
        _VOCAB["busy"] = True

        def build():
            from collections import Counter
            v = Counter()
            db = SessionLocal()
            try:
                for (goods,) in db.query(Mark.goods).yield_per(5000):
                    for t in (goods or {}).values():
                        v.update(w.lower() for w in re.findall(r"[^\W\d_]+", t or ""))
                _VOCAB.update(v=v, at=_t.time())
            except Exception as e:
                print(f"[ProWatch] vocabular produse: {e}")
            finally:
                db.close()
                _VOCAB["busy"] = False
        threading.Thread(target=build, daemon=True).start()
    return _VOCAB["v"]


def _no_rep(name: str) -> bool:
    """TMview pune „NEDESEMNAT” (adresa „*****”) când marca nu are mandatar — nu e un nume (ex. 042288)."""
    t = re.sub(r"[^A-Z*]", "", (name or "").upper())
    return not t.strip("*") or t.startswith("NEDESEMNAT") or t.startswith("NONE")


def fix_reg_unread() -> int:
    """O singură dată (27.11.2026): mărcile înregistrate a căror fișă din buletinul lunar avea (111) fără număr
    citibil au fost trecute drept „Cereri admise” (ex. M 2024 11512, BOPI 10/2025). Evenimentul din buletinul
    lunar devine „Mărci înregistrate” când marca e înregistrată (nr. din TMview), fără alt eveniment de
    înregistrare, iar data înregistrării e cu cel mult 75 de zile înaintea buletinului."""
    from sqlalchemy import String
    db = SessionLocal()
    try:
        key = "migration:reg-unread-v1"
        if db.get(SourceFile, key) is not None:
            return 0
        reg_lbl, adm_lbl = CHAPTER_LABEL["registered"], CHAPTER_LABEL["admitted"]
        n, ex = 0, []
        for m in db.query(Mark).filter(Mark.status == "Înregistrată", Mark.reg_number != "",
                                       Mark.events.cast(String).like("%completat din TMview%")):
            evs = m.events or []
            if any(e.get("chapter") == reg_lbl for e in evs) or not (m.reg_date or "")[:4].isdigit():
                continue
            cand = [e for e in evs if e.get("chapter") == adm_lbl and re.fullmatch(r"BOPI \d{2}/\d{4}", e.get("bopi") or "")
                    and m.reg_date <= (e.get("date") or "") <= (date.fromisoformat(m.reg_date) + timedelta(days=75)).isoformat()]
            if not cand:
                continue
            tgt = cand[0]
            m.events = [dict(e, chapter=reg_lbl, reg_number=m.reg_number) if e is tgt else e for e in evs]
            procedura.apply(db, m, source="corectură (111) necitit")
            n += 1
            if len(ex) < 20:
                ex.append(m.app_number)
        db.add(SourceFile(url=key, kind="migration", status="ok", label=f"înregistrate cu (111) necitit: {n} {ex}"))
        db.commit()
        print(f"[MIG] (111) necitit → Mărci înregistrate: {n} mărci, ex. {ex}")
        return n
    finally:
        db.close()


scan111_job: Dict = {"running": False, "files_done": 0, "files_total": 0, "fixed": 0, "current": "", "examples": []}


def scan_reg_unread() -> None:
    """O singură trecere (cerută de user 27.11.2026): toate buletinele lunare, doar fișele cu (111) fără
    număr citibil. Marca respectivă devine „Mărci înregistrate” la data buletinului (data publicării
    înregistrării), fără să se atingă alte date. Doar PDF-uri OSIM — fără TMview. Progres pe fișier în
    SourceFile („scan111:<url>”), deci reluarea după restart continuă de unde a rămas."""
    import time as _t
    if scan111_job["running"]:
        return
    db = SessionLocal()
    try:
        if db.get(SourceFile, "migration:scan111-v1") is not None:
            return
    finally:
        db.close()
    scan111_job["running"] = True
    try:
        srcs = [x for x in list_sources() if x["kind"] == "monthly"]
        scan111_job["files_total"] = len(srcs)
        reg_lbl, adm_lbl = CHAPTER_LABEL["registered"], CHAPTER_LABEL["admitted"]
        for src in srcs:
            key = "scan111:" + src["url"]
            db = SessionLocal()
            try:
                if db.get(SourceFile, key) is not None:
                    scan111_job["files_done"] += 1
                    continue
            finally:
                db.close()
            while job["running"]:                 # nu peste citirea buletinelor noi
                _t.sleep(60)
            scan111_job["current"] = src["label"]
            path, n = None, 0
            try:
                path = _download(src["url"])
                if path:
                    bdate = src["date"].isoformat()
                    db = SessionLocal()
                    try:
                        for chapter, rec in parse_pdf(path, "monthly", want_images=False):
                            if not rec.get("has_111") or rec.get("reg_number"):
                                continue
                            m = db.get(Mark, rec["app_number"])
                            if m is None:
                                continue
                            evs = m.events or []
                            if any(e.get("chapter") == reg_lbl and e.get("bopi") == src["label"] for e in evs):
                                continue
                            hit = next((e for e in evs if e.get("chapter") == adm_lbl and e.get("bopi") == src["label"]), None)
                            if hit is not None:
                                m.events = [dict(e, chapter=reg_lbl) if e is hit else e for e in evs]
                            else:
                                _add_event(m, {"date": bdate, "bopi": src["label"], "chapter": reg_lbl})
                            if m.status in ("Cerere publicată", "Admisă la înregistrare", ""):
                                m.status, m.status_date = "Înregistrată", bdate
                            if not m.reg_date:
                                m.reg_date = bdate
                            m.expiry_date = expiry_of(m)
                            procedura.apply(db, m, source="corectură (111) necitit, " + src["label"])
                            n += 1
                            if len(scan111_job["examples"]) < 30:
                                scan111_job["examples"].append(f"{m.app_number} ({src['label']})")
                        db.merge(SourceFile(url=key, kind="scan111", status="ok", label=f"{src['label']}: {n}"))
                        db.commit()
                    finally:
                        db.close()
                else:
                    db = SessionLocal()
                    try:
                        db.merge(SourceFile(url=key, kind="scan111", status="ok", label=f"{src['label']}: lipsă"))
                        db.commit()
                    finally:
                        db.close()
            except Exception as e:
                print(f"[SCAN111] {src['label']}: {type(e).__name__}: {e}")
            finally:
                if path and os.path.exists(path):
                    os.remove(path)
            scan111_job["fixed"] += n
            scan111_job["files_done"] += 1
            if n:
                print(f"[SCAN111] {src['label']}: {n} mărci înregistrate cu (111) necitit")
        db = SessionLocal()
        try:
            total = scan111_job["fixed"]
            db.merge(SourceFile(url="migration:scan111-v1", kind="migration", status="ok",
                                label=f"trecere (111) necitit terminată: {total} mărci corectate"))
            db.commit()
        finally:
            db.close()
    finally:
        scan111_job.update(running=False, current="")


errata_job: Dict = {"running": False, "files_done": 0, "files_total": 0, "fixed": [], "current": ""}


def _yield_tmview() -> None:
    """Citirea PDF-urilor ține procesorul (același proces, un singur nucleu efectiv): cât rulează o tură
    TMview (mărci expirate / stări / fișe), trecerea prin erate așteaptă — altfel tura mergea de ~20 de ori
    mai încet (29.11.2026: 12 mărci în 40 de minute)."""
    import time as _t
    while exp_job.get("running") or old_job.get("running") or status_job.get("running"):
        _t.sleep(10)


def scan_errata_images() -> None:
    """O singură trecere (29.11.2026, S.O.S. ROMÂNIA M 2024 08989 cu logo-ul Bon Bonbon): paginile de ERATĂ
    fără fișe INID dădeau logo-ul mărcii din erată ultimei mărci citite din buletin. Se caută paginile
    de erată cu imagine, se refac decupajul și „ultima marcă” ca la citire, iar dacă marca are exact
    acel logo, îl scoatem. Doar PDF-uri OSIM — fără TMview. Reluare după restart prin „errata:<url>”."""
    import time as _t
    import pdfplumber
    from bopi_parser import RE_APP, RE_ERATA, WATERMARK, _thumb, compact_app
    from db import MarkImageHQ
    if errata_job["running"]:
        return
    db = SessionLocal()
    try:
        if db.get(SourceFile, "migration:errata-img-v1") is not None:
            return
    finally:
        db.close()
    errata_job["running"] = True

    def same_img(a: bytes, b: bytes) -> bool:
        if a == b:
            return True
        try:
            import io
            from PIL import Image, ImageChops, ImageStat
            x, y = Image.open(io.BytesIO(a)).convert("RGB"), Image.open(io.BytesIO(b)).convert("RGB")
            return x.size == y.size and sum(ImageStat.Stat(ImageChops.difference(x, y)).mean) / 3 < 4
        except Exception:
            return False

    def last_app_before(pdf, i):
        for j in range(i - 1, max(i - 80, -1), -1):
            pg = pdf.pages[j]
            try:
                clean = pg.filter(lambda o: WATERMARK not in (o.get("fontname") or ""))
                for box in ((pg.width / 2, 0, pg.width, pg.height), (0, 0, pg.width / 2, pg.height)):
                    found = sorted(clean.crop(box, strict=False).search(RE_APP.pattern, regex=True, case=False),
                                   key=lambda m: m["top"])
                    if found:
                        return compact_app(found[-1]["groups"][0])
            finally:
                pg.flush_cache()               # altfel tot PDF-ul rămâne în memorie (serverul cădea)
        return None

    try:
        # Întâi buletinul cunoscut (BOPI 08.10.2024), apoi toate în ordine.
        srcs = sorted([x for x in list_sources() if x["kind"] in ("daily", "admise", "monthly")],
                      key=lambda x: (not x["url"].endswith("bopi08102024.pdf"),))
        errata_job["files_total"] = len(srcs)
        for src in srcs:
            key = "errata:" + src["url"].split("#")[0]
            db = SessionLocal()
            try:
                if db.get(SourceFile, key) is not None:
                    errata_job["files_done"] += 1
                    continue
            finally:
                db.close()
            while job["running"]:
                _t.sleep(60)
            _yield_tmview()
            errata_job["current"] = src["label"]
            # Marcat „început” înainte de citire: dacă serverul cade pe acest buletin (memorie), la repornire
            # e sărit, nu reluat la nesfârșit (29.11.2026: BOPI 21.09.2023 repornea serverul în buclă).
            db = SessionLocal()
            try:
                db.merge(SourceFile(url=key, kind="errata", status="started", label=f"{src['label']}: început"))
                db.commit()
            finally:
                db.close()
            path, hits = None, []
            try:
                path = _download(src["url"].split("#")[0])
                if path:
                    with pdfplumber.open(path) as pdf:
                        for i, page in enumerate(pdf.pages):
                            if i % 10 == 0:
                                _yield_tmview()
                            if not page.images:
                                page.flush_cache()
                                continue
                            clean = page.filter(lambda o: WATERMARK not in (o.get("fontname") or ""))
                            full = clean.extract_text() or ""
                            if RE_APP.findall(full) or not RE_ERATA.search(full):
                                page.flush_cache()
                                continue
                            owner = last_app_before(pdf, i)
                            crops = []
                            for box in ((0, 0, page.width / 2, page.height), (page.width / 2, 0, page.width, page.height)):
                                for img in clean.crop(box, strict=False).images:
                                    b = _thumb(page, img)
                                    if b:
                                        crops.append(b)
                            if owner and crops:
                                hits.append((owner, crops))
                            page.flush_cache()
                    db = SessionLocal()
                    fixed_here = []
                    try:
                        for owner, crops in hits:
                            img = db.get(MarkImage, owner)
                            m = db.get(Mark, owner)
                            if img is None or m is None or not any(same_img(img.data, c) for c in crops):
                                continue
                            db.delete(img)
                            hq = db.get(MarkImageHQ, owner)
                            m.has_image = bool(hq is not None and hq.status == "ok" and hq.data)
                            m.mark_type = ("Combinată" if m.has_image and m.name else
                                           "Figurativă" if m.has_image else "Verbală")
                            errata_job["fixed"].append(f"{owner} ({src['label']})")
                            fixed_here.append(owner)
                            print(f"[ERATA] {owner}: logo din erata {src['label']} scos")
                        db.merge(SourceFile(url=key, kind="errata", status="ok", label=f"{src['label']}: {len(fixed_here)} {' '.join(fixed_here)}".strip()))
                        db.commit()
                    finally:
                        db.close()
                else:
                    db = SessionLocal()
                    try:
                        db.merge(SourceFile(url=key, kind="errata", status="ok", label=f"{src['label']}: lipsă"))
                        db.commit()
                    finally:
                        db.close()
            except Exception as e:
                print(f"[ERATA] {src['label']}: {type(e).__name__}: {e}")
            finally:
                if path and os.path.exists(path):
                    os.remove(path)
            errata_job["files_done"] += 1
        db = SessionLocal()
        try:
            # Totalul din baza de date (contorul din memorie se pierde la repornire).
            fx, skipped = [], []
            for lbl, st in db.query(SourceFile.label, SourceFile.status).filter(SourceFile.kind == "errata"):
                if st == "started":
                    skipped.append((lbl or "").split(":")[0])
                fx += re.findall(r"\b[MR]\d{6,10}\b", lbl or "")
            if not fx:
                fx = errata_job["fixed"]
            db.merge(SourceFile(url="migration:errata-img-v1", kind="migration", status="ok",
                                label=f"logo-uri greșite din pagini de erată scoase: {len(fx)} {fx[:40]}"
                                      + (f"; buletine sărite (server căzut): {skipped}" if skipped else "")))
            db.commit()
        finally:
            db.close()
    finally:
        errata_job.update(running=False, current="")


def fix_stub_links() -> int:
    """Zilnic și la pornire (28.11.2026, ex. PROTECT MARK M 2014 04931 ↔ R134607): marca reînnoită / cedată păstrată pe
    nr. de marcă („R…”), al cărei tabel BOPI dă nr. de depozit, se unește cu marca originală când originalul n-are
    nr. de înregistrare (buletinul înregistrării necitit). Altfel apar două fișe și doi titulari."""
    from sqlalchemy import String
    db = SessionLocal()
    try:
        key = "migration:stub-links-v1"      # rulează zilnic: păstrează rezultatul ultimei treceri cu unificări
        n, ex = 0, []
        for stub in db.query(Mark).filter(Mark.app_number.like("R%"), Mark.events.cast(String).like('%"app": "M%')).all():
            apps = {e.get("app") for e in (stub.events or []) if re.fullmatch(r"M\d{8,10}", e.get("app") or "")}
            if len(apps) != 1:
                continue
            m = db.get(Mark, apps.pop())
            reg = stub.app_number[1:]
            if m is None or (m.reg_number and m.reg_number.lstrip("0") != reg):
                continue
            if not m.reg_number:
                m.reg_number = reg
            if not m.reg_date and stub.reg_date:
                m.reg_date = stub.reg_date
            _merge_stub(db, m)
            _recompute_holder(m)
            m.expiry_date = expiry_of(m)
            m.name_norm, m.holder_norm, m.rep_norm = norm(m.name), norm(m.holder), norm(m.representative)
            n += 1
            if len(ex) < 30:
                ex.append(f"{m.app_number}↔{stub.app_number}")
            if n % 200 == 0:
                db.commit()
        if n or db.get(SourceFile, key) is None:
            db.merge(SourceFile(url=key, kind="migration", status="ok",
                                label=f"{date.today():%d.%m.%Y} fișe R… unite cu originalul: {n} {ex}"))
        db.commit()
        print(f"[MIG] fișe R… unite cu originalul: {n}, ex. {ex}")
        return n
    finally:
        db.close()


_SPACED_TOK = re.compile(r"\S+")


def _is_spaced_name(name: str) -> bool:
    """Denumire citită din BOPI cu literele despărțite (ex. M 2008 04255: „D IN O Z A U R ILO R”):
    cel puțin 5 bucăți de câte 1–3 caractere la rând, dintre care minim 4 de o singură literă."""
    run = singles = 0
    for t in _SPACED_TOK.findall(name or ""):
        if len(t) <= 3:
            run += 1
            singles += len(t) == 1 and t.isalnum()
            if run >= 5 and singles >= 4:
                return True
        else:
            run = singles = 0
    return False


def _compact(s: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", norm(s or "").upper())


def split_name_disclaimers() -> int:
    """O singură trecere (01.12.2026, cererea userului, ex. M 2005 11580): declarațiile lipite de denumire
    („La înregistrare solicitantul a invocat prevederile art.5 alin.II…”, notificări OSIM etc.) se mută din
    denumire în câmpul declarațiilor — acolo unde stă și declarația de neinvocare a unui drept exclusiv."""
    from bopi_parser import split_disclaimer
    key = "migration:name-disc-v1"
    db = SessionLocal()
    try:
        if db.get(SourceFile, key) is not None:
            return 0
        n, ex = 0, []
        rows = db.query(Mark.app_number, Mark.name).filter(Mark.name != "").all()
        for a, name in rows:
            if len(name or "") < 40:
                continue
            nm, disc = split_disclaimer(name)
            if not disc or nm == name:
                continue
            m = db.get(Mark, a)
            m.name, m.name_norm = nm, norm(nm)
            if disc not in (m.disclaimer or ""):
                m.disclaimer = (m.disclaimer + " " + disc).strip() if m.disclaimer else disc
            n += 1
            if len(ex) < 20:
                ex.append(f"{a}: {nm[:60]}")
            if n % 200 == 0:
                db.commit()
        db.merge(SourceFile(url=key, kind="migration", status="ok",
                            label=f"{date.today():%d.%m.%Y} declarații mutate din denumire: {n} {ex}"))
        db.commit()
        print(f"[MIG] declarații mutate din denumire: {n}, ex. {ex}")
        return n
    finally:
        db.close()


# Denumiri corectate manual (verificate de user / la vedere), aplicate o dată la pornire.
NAME_FIXES = {
    # 01.12.2026: litere despărțite + text dublat în BOPI; denumirea din TMview
    "M201406789": "PARTIDUL DREPTĂŢII DEMNITĂŢII SOLIDARITĂŢII NAŢIONALE PDDSN",
    # 01.12.2026: litere despărțite; TMview are doar „DOCPROCESS”, textul complet e cel din BOPI, refăcut
    "M200505070": "DOCPROCESS CONNECTING PEOPLE, DOCUMENTS AND PROCESSES",
}


def apply_name_fixes() -> int:
    key = "migration:name-fixes-v1"
    db = SessionLocal()
    try:
        if db.get(SourceFile, key) is not None:
            return 0
        n = 0
        for a, nm in NAME_FIXES.items():
            m = db.get(Mark, a)
            if m is not None and m.name != nm:
                m.name, m.name_norm = nm, norm(nm)
                n += 1
        db.merge(SourceFile(url=key, kind="migration", status="ok",
                            label=f"{date.today():%d.%m.%Y} denumiri corectate manual: {n} {list(NAME_FIXES)}"))
        db.commit()
        return n
    finally:
        db.close()


# Fișe refăcute manual din buletinul original (câmp → valoare), aplicate o dată la pornire.
MARK_FIXES = {
    # 01.12.2026: BOPI 09/2002 p. 186 — în (540) era declarația; denumirea din tabelul-sumar și indexul
    # de denumiri al aceluiași buletin (p. 31, 54); titularul și mandatarul fără literele despărțite.
    "M200201358": {
        "name": "ORPHEE BEINOGLOU INTERNATIONAL FORWARDERS",
        "disclaimer": "Alineatul 4 din regulamentul de aplicare al Legii 84/1998, solicitantul nu revendică "
                      "drept de folosinţă exclusivă pentru INTERNATIONAL FORWARDERS S.A. 1014618 / 7.08.2002",
        "holder": "ORPHEE BEINOGLOU INTERNATIONAL FORWARDERS SA",
        "holder_address": "ORPHEE BEINOGLOU INTERNATIONAL FORWARDERS SA, Bd. Syggrou & Evrypidou no. 2, "
                          "KALITHEA GRECIA",
        "representative": "AGV AGENTIE DE PROPRIETATE INDUSTRIALA SRL",
        "colors": "maro, galben",
    },
}


def apply_mark_fixes() -> int:
    key = "migration:mark-fixes-v1"
    db = SessionLocal()
    try:
        if db.get(SourceFile, key) is not None:
            return 0
        n = 0
        for a, fields in MARK_FIXES.items():
            m = db.get(Mark, a)
            if m is None:
                continue
            for f, v in fields.items():
                setattr(m, f, v)
            m.name_norm, m.holder_norm = norm(m.name), norm(m.holder)
            if hasattr(m, "rep_norm"):
                m.rep_norm = norm(m.representative)
            m.events = [dict(e, name=m.name, holder=m.holder, holder_address=m.holder_address,
                             representative=m.representative) if e.get("bopi") == "BOPI 09/2002" else e
                        for e in (m.events or [])] if a == "M200201358" else m.events
            n += 1
        db.merge(SourceFile(url=key, kind="migration", status="ok",
                            label=f"{date.today():%d.%m.%Y} fișe refăcute din buletinul original: {n} {list(MARK_FIXES)}"))
        db.commit()
        return n
    finally:
        db.close()


# 01.12.2026: denumirile reale ale mărcilor cu declarația în (540), din tabelul-sumar și indexul de
# denumiri al buletinului (TMview nu le are). Declarația trece în câmpul ei.
DISC_NAME_FIXES = {
    "M200200276": "PLUS TV",                       # BOPI 10/2002 p. 19, 48
    "M200200654": "RUBINIU",                       # BOPI 09/2002 p. 25, 52
    "M200201274": "TGI INTERNATIONAL",             # BOPI 09/2002 p. 29, 54
    "M200202721": "VACANŢE & CĂLĂTORII",           # BOPI 01/2003 p. 22, 44
    "M200105059": "SALAM DE VARA USCAT SOANCA",    # BOPI 03/2002 p. 43, 61
    "M200103543": "SNAM SURSELE SICULENI",         # BOPI 07/2002 p. 12, 55
}
# Antetul paginilor BOPI 2000–2003 (font fără tabel de caractere), lipit uneori de ultimul câmp al fișei.
RE_PAGE_JUNK = re.compile(r"\s*!\"#\$%&[’']\"#\(\)\*&\+&,#\(-\$\(\./\)\./&\$%,%\$\(&[’']-?\s*")
field_job: Dict = {"running": False, "step": "", "colors": 0, "names": 0, "holders": 0, "reps": 0,
                   "holders_tmview": 0, "holders_left": 0, "reps_left": 0, "examples": []}


def clean_fields() -> None:
    """O singură trecere (01.12.2026, cererea userului): (1) declarația din (540) în locul denumirii,
    (2) gunoiul din antetul paginii și declarațiile lipite în câmpul „Culori”, (3) titularii și mandatarii
    cu litere despărțite — înlocuiți cu aceeași denumire scrisă corect la alte mărci (literele identice),
    apoi, pentru titularii rămași, cu titularul din căutarea TMview (tot la litere identice)."""
    import time as _t
    from collections import Counter
    from sqlalchemy import or_
    key = "migration:field-clean-v1"
    if field_job["running"]:
        return
    db = SessionLocal()
    try:
        if db.get(SourceFile, key) is not None:
            return
    finally:
        db.close()
    field_job["running"] = True

    def ex(t):
        if len(field_job["examples"]) < 40:
            field_job["examples"].append(t)

    def add_disc(m, d):
        d = (d or "").strip(" ,.;")
        if d and d not in (m.disclaimer or ""):
            m.disclaimer = (m.disclaimer + " " + d).strip() if m.disclaimer else d

    try:
        # (1) denumirile
        field_job["step"] = "denumiri"
        db = SessionLocal()
        try:
            for a, nm in DISC_NAME_FIXES.items():
                m = db.get(Mark, a)
                if m is None or m.name == nm:
                    continue
                add_disc(m, m.name)
                m.name, m.name_norm = nm, norm(nm)
                m.events = [dict(e, name=nm) if (e.get("name") or "").startswith(("Alineatul", "Titularul"))
                            else e for e in (m.events or [])]
                field_job["names"] += 1
            db.commit()
        finally:
            db.close()
        # (2) culorile
        field_job["step"] = "culori"
        db = SessionLocal()
        try:
            for m in db.query(Mark).filter(Mark.colors != "", or_(Mark.colors.like('%!"#$%'),
                                           Mark.colors.like("%conformitate%"), Mark.colors.like("%Alineatul%"),
                                           Mark.colors.like("%revendic%"))).all():
                c = RE_PAGE_JUNK.sub(" ", m.colors).strip()
                c = re.sub(r"\s+", " ", c)
                k = re.search(r"\s*(?:[ÎI]n conformitate|Alineatul|Conform|Solicitantul|Titularul)", c)
                if k and k.start() > 0:
                    add_disc(m, c[k.start():])
                    c = c[:k.start()]
                c = re.sub(r"[\s,;]*,\s*,", ",", c).strip(" ,;.")
                if c != m.colors:
                    if len(field_job["examples"]) < 10:
                        ex(f"{m.app_number} culori: {c}")
                    m.colors = c
                    field_job["colors"] += 1
            db.commit()
        finally:
            db.close()
        # (3) titulari și mandatari, din variantele scrise corect în bază
        for col, ncol, cnt in (("holder", "holder_norm", "holders"), ("representative", "rep_norm", "reps")):
            field_job["step"] = col
            db = SessionLocal()
            try:
                best: Dict[str, Counter] = {}
                bad = []
                for a, v in db.query(Mark.app_number, getattr(Mark, col)).filter(getattr(Mark, col) != "").yield_per(5000):
                    if _is_spaced_name(v):
                        bad.append(a)
                    else:
                        best.setdefault(_compact(v), Counter())[v] += 1
                left = 0
                for i, a in enumerate(bad):
                    m = db.get(Mark, a)
                    old = getattr(m, col)
                    hit = best.get(_compact(old))
                    if not hit:
                        left += 1
                        continue
                    new = hit.most_common(1)[0][0]
                    setattr(m, col, new)
                    setattr(m, ncol, norm(new))
                    if col == "holder" and (m.holder_address or "").startswith(old):
                        m.holder_address = new + m.holder_address[len(old):]
                    if col == "representative" and (m.representative_address or "").startswith(old):
                        m.representative_address = new + m.representative_address[len(old):]
                    m.events = [dict(e, **{col: new}) if e.get(col) == old else e for e in (m.events or [])]
                    field_job[cnt] += 1
                    if field_job[cnt] <= 5:
                        ex(f"{a} {col}: {new}")
                    if i % 200 == 0:
                        db.commit()
                db.commit()
                field_job["holders_left" if col == "holder" else "reps_left"] = left
            finally:
                db.close()
        # (4) titularii rămași: din căutarea TMview (loturi de 25), doar la litere identice
        field_job["step"] = "titulari TMview"
        db = SessionLocal()
        try:
            todo = [a for (a, v) in db.query(Mark.app_number, Mark.holder).filter(Mark.holder != "")
                    .yield_per(5000) if _is_spaced_name(v) and (re.fullmatch(r"M\d{9}", a) or a.isdigit())]
        finally:
            db.close()
        for i in range(0, len(todo), 25):
            while _tmview_paused():
                _t.sleep(60)
            batch = todo[i:i + 25]
            found = _old_lookup(batch)
            db = SessionLocal()
            try:
                for a in batch:
                    t = found.get(a) or {}
                    names = [str(h).strip() for h in _listify(t.get("applicantName")) if str(h).strip()]
                    new = "; ".join(names)
                    m = db.get(Mark, a)
                    if m is None or not new or _is_spaced_name(new):
                        continue
                    old = m.holder
                    if _compact(new) != _compact(old):
                        continue
                    m.holder, m.holder_norm = new, norm(new)
                    if (m.holder_address or "").startswith(old):
                        m.holder_address = new + m.holder_address[len(old):]
                    m.events = [dict(e, holder=new) if e.get("holder") == old else e for e in (m.events or [])]
                    field_job["holders_tmview"] += 1
                db.commit()
            finally:
                db.close()
            _t.sleep(5)
        field_job["holders_left"] = max(0, len(todo) - field_job["holders_tmview"])
        field_job["step"] = "gata"
        db = SessionLocal()
        try:
            db.merge(SourceFile(url=key, kind="migration", status="ok", label=(
                f"{date.today():%d.%m.%Y} denumiri: {field_job['names']}, culori: {field_job['colors']}, "
                f"titulari: {field_job['holders']} + TMview {field_job['holders_tmview']} (rămași "
                f"{field_job['holders_left']}), mandatari: {field_job['reps']} (rămași {field_job['reps_left']})")))
            db.commit()
        finally:
            db.close()
    finally:
        field_job["running"] = False


def clean_event_names() -> int:
    """O singură trecere (01.12.2026, ex. M 2015 06783): în istoricul mărcii (evenimentele din buletine)
    titularul / mandatarul / denumirea cu litere despărțite se înlocuiesc cu varianta scrisă corect —
    câmpul principal al mărcii sau aceeași denumire scrisă corect la alte mărci (literele identice)."""
    from collections import Counter
    key = "migration:event-names-v1"
    db = SessionLocal()
    try:
        if db.get(SourceFile, key) is not None:
            return 0
        best: Dict[str, Counter] = {}
        bad = []
        for a, h, r, nm, ev in db.query(Mark.app_number, Mark.holder, Mark.representative, Mark.name,
                                        Mark.events).yield_per(2000):
            for v in (h, r):
                if v and not _is_spaced_name(v):
                    best.setdefault(_compact(v), Counter())[v] += 1
            if any(_is_spaced_name(e.get(f) or "") for e in (ev or []) for f in ("holder", "representative", "name")):
                bad.append(a)
    finally:
        db.close()
    n, ex = 0, []
    for i in range(0, len(bad), 300):
        db = SessionLocal()
        try:
            for a in bad[i:i + 300]:
                m = db.get(Mark, a)
                main = {"holder": m.holder, "representative": m.representative, "name": m.name}
                evs, changed = [], False
                for e in (m.events or []):
                    e2 = dict(e)
                    for f in ("holder", "representative", "name"):
                        v = e.get(f) or ""
                        if not _is_spaced_name(v):
                            continue
                        c = _compact(v)
                        new = main[f] if main[f] and not _is_spaced_name(main[f]) and _compact(main[f]) == c else ""
                        if not new and f != "name" and best.get(c):
                            new = best[c].most_common(1)[0][0]
                        if new:
                            e2[f] = new
                            addr = f + "_address"
                            if (e2.get(addr) or "").startswith(v):
                                e2[addr] = new + e2[addr][len(v):]
                            changed = True
                    evs.append(e2)
                if changed:
                    m.events = evs
                    n += 1
                    if len(ex) < 15:
                        ex.append(a)
            db.commit()
        finally:
            db.close()
    db = SessionLocal()
    try:
        db.merge(SourceFile(url=key, kind="migration", status="ok",
                            label=f"{date.today():%d.%m.%Y} istoric cu litere despărțite corectat: {n} din {len(bad)} {ex}"))
        db.commit()
    finally:
        db.close()
    print(f"[MIG] istoric cu litere despărțite: {n} din {len(bad)}")
    return n


spaced_job: Dict = {"running": False, "candidates": 0, "checked": 0, "fixed": 0, "kept": [], "examples": []}


def fix_spaced_names() -> int:
    """O singură trecere (01.12.2026, cererea userului): denumirile cu litere despărțite se înlocuiesc cu
    denumirea din căutarea TMview (loturi de 25), doar dacă literele sunt aceleași — TMview are spațiile
    corecte între cuvinte. Celelalte rămân neschimbate și se raportează („kept”)."""
    import time as _t
    from sqlalchemy import or_
    from db import IS_PG
    # v2 (01.12.2026): după mutarea declarațiilor din denumire, a doua trecere pe cele rămase.
    # v3: loturile la care TMview n-a răspuns se reîncearcă; se acceptă și denumirea TMview aproape identică
    # (diacritice citite greșit, ex. „P O P U L A R {” = POPULARĂ) sau care o cuprinde pe cea din BOPI.
    # v4: denumirile pe care lotul de 25 nu le-a adus se caută câte una (ex. M 2005 11580 — singură e găsită).
    key = "migration:spaced-names-v4"
    if spaced_job["running"]:
        return 0
    db = SessionLocal()
    try:
        if db.get(SourceFile, key) is not None:
            return 0
        q = db.query(Mark.app_number, Mark.name).filter(Mark.name != "")
        if IS_PG:
            q = q.filter(Mark.name.op("~")(r"(\S{1,3}\s+){4,}\S{1,3}"))
        todo = [(a, n) for a, n in q.all() if _is_spaced_name(n)
                and (re.fullmatch(r"M\d{9}", a) or a.isdigit())]
    finally:
        db.close()
    spaced_job.update(running=True, candidates=len(todo), checked=0, fixed=0, kept=[], examples=[])
    print(f"[SPACED] denumiri cu litere despărțite: {len(todo)}")
    try:
        for i in range(0, len(todo), 25):
            while _tmview_paused():
                _t.sleep(60)
            batch = dict(todo[i:i + 25])
            found = _old_lookup(list(batch))
            for _retry in range(2):
                if any((found.get(a) or {}).get("tmName") for a in batch):
                    break
                _t.sleep(30)                       # TMview n-a dat nimic pe tot lotul: încă o dată
                found = _old_lookup(list(batch))
            for a in batch:
                if not (found.get(a) or {}).get("tmName"):
                    _t.sleep(3)
                    found.update(_old_lookup([a]))
            db = SessionLocal()
            try:
                for a, old in batch.items():
                    spaced_job["checked"] += 1
                    hit = found.get(a) or {}
                    new = re.sub(r"\s+", " ", (hit.get("tmName") or "")).strip()
                    m = db.get(Mark, a)
                    if m is None:
                        continue
                    co, cn = _compact(old), _compact(new)
                    import difflib
                    close = bool(cn) and (cn == co or (len(co) >= 8 and co in cn) or
                                          difflib.SequenceMatcher(None, co, cn).ratio() >= 0.85)
                    if new and not _is_spaced_name(new) and close:
                        m.name, m.name_norm = new, norm(new)
                        spaced_job["fixed"] += 1
                        if len(spaced_job["examples"]) < 30:
                            spaced_job["examples"].append(f"{a}: {new}")
                    elif len(spaced_job["kept"]) < 200:
                        spaced_job["kept"].append(f"{a}: {old} | TMview: {new or '-'}")
                db.commit()
            finally:
                db.close()
            _t.sleep(5)
        db = SessionLocal()
        try:
            db.merge(SourceFile(url=key, kind="migration", status="ok",
                                label=f"{date.today():%d.%m.%Y} denumiri cu litere despărțite: {spaced_job['candidates']}, "
                                      f"corectate din TMview: {spaced_job['fixed']}, rămase: "
                                      f"{spaced_job['candidates'] - spaced_job['fixed']} {spaced_job['examples'][:10]}"))
            db.commit()
        finally:
            db.close()
        return spaced_job["fixed"]
    finally:
        spaced_job["running"] = False


def clean_no_rep() -> int:
    """O singură dată: mandatarul „NEDESEMNAT” preluat din TMview înainte de 26.11.2026 devine gol."""
    db = SessionLocal()
    try:
        key = "migration:no-rep-v1"
        if db.get(SourceFile, key) is not None:
            return 0
        n = 0
        for m in db.query(Mark).filter(Mark.representative.ilike("%nedesemnat%")):
            if _no_rep(m.representative):
                m.representative, m.rep_norm, m.representative_address = "", "", ""
                n += 1
        db.add(SourceFile(url=key, kind="migration", status="ok", label=f"mandatar NEDESEMNAT golit: {n}"))
        db.commit()
        print(f"[MIG] mandatar NEDESEMNAT golit la {n} mărci")
        return n
    finally:
        db.close()


def _apply_detail(m: Mark, d: Dict, app: str, tc: str, db=None) -> bool:
    """Fișa TMview aplicată unei mărci: produse (unde lipsesc / BOPI dă doar titlul clasei), adresă,
    date, tip, Viena, reprezentant, stare. Întoarce True dacă s-au completat produse."""
    found = False
    gs = {}
    for g in d.get("goodAndServices") or []:
        c = str(g.get("niceClass") or "").lstrip("0")
        if c.isdigit() and (g.get("goodsAndServices") or "").strip():
            gs[c] = clean_goods_text((gs.get(c, "") + " " + g["goodsAndServices"].strip()).strip(), _goods_vocab())
    if gs and (app.startswith("R") or "|gsneed" in tc or not m.goods):
        keep = {str(c) for c in (m.classes or [])} if app.startswith("R") else set()
        # Doar clasele reînnoite (o reînnoire poate fi parțială); fără clase cunoscute — toate.
        m.goods = {c: t for c, t in gs.items() if not keep or c in keep} or m.goods
        if not m.classes or not app.startswith("R"):
            m.classes = sorted(int(c) for c in gs)
        found = True
    elif gs and m.goods:
        # BOPI a tipărit uneori doar titlul clasei („Publicitate; conducerea… lucrări de birou.”),
        # iar fișa OSIM / TMview are lista completă care îl continuă — o preferăm (M 2016 01750).
        g = dict(m.goods)
        for c, t in gs.items():
            old = (g.get(c) or "").strip().rstrip(".")
            if old and len(t) > len(old) + 20 and norm(t).startswith(norm(old)[:60]):
                g[c] = t
        if g != m.goods:
            m.goods = g
            found = True
    a = (d.get("applicants_detail") or [{}])[0]
    # Titular necitit din BOPI (ex. M 2019 00680) sau cu literele spațiate („C A L U S C H I C E Z A R”).
    if (not m.holder or _SPACED.match(m.holder)) and (a.get("name") or "").strip():
        m.holder = a["name"].strip()
        m.holder_norm = norm(m.holder)
    if a.get("address") and (not m.holder_address or m.holder_address == m.holder):
        m.holder_address = ", ".join(p for p in [m.holder or a.get("name"), a["address"].replace("\n", ", "),
                                                 a.get("country") or ""] if p)
    if not m.filing_date and d.get("applicationDate"):
        m.filing_date = d["applicationDate"][:10]
    if not m.expiry_date and (d.get("expiryDate") or "")[:4].isdigit():
        m.expiry_date = d["expiryDate"][:10]
    elif (d.get("expiryDate") or "")[:4].isdigit() and d["expiryDate"][:10] > (m.expiry_date or "") \
            and (d.get("markCurrentStatusCode") or "").lower().startswith("regist") and m.status == "Înregistrată":
        # Reînnoire nepublicată / din buletin necitibil (BOPI 10/2017–04/2019): TMview are noua expirare.
        m.events = sorted((m.events or []) + [{"date": date.today().isoformat(), "bopi": "TMview",
                          "chapter": "Reînnoire", "detail": f"valabilă până la {d['expiryDate'][8:10]}.{d['expiryDate'][5:7]}.{d['expiryDate'][:4]} (din TMview)",
                          "expiry": d["expiryDate"][:10]}], key=lambda e: e["date"])
        m.expiry_date = d["expiryDate"][:10]
    # Restul câmpurilor fișei, doar unde lipsesc (BOPI rămâne sursa de referință).
    rd = (d.get("registrationDate") or "")[:10]
    # Mărcile din arhivă au ca dată a înregistrării data buletinului lunar care a publicat
    # înregistrarea; TMview are data exactă (decizia) — o preferăm.
    from_monthly = any(e.get("chapter") == "Mărci înregistrate" and e.get("date") == m.reg_date
                       and "/" in (e.get("bopi") or "") for e in (m.events or []))
    if rd[:4].isdigit() and (not m.reg_date or (from_monthly and not app.startswith("R"))):
        m.reg_date = rd
    if not m.publication_date and (d.get("publicationDate") or "")[:4].isdigit():
        m.publication_date = d["publicationDate"][:10]
    # Tipul: din TMview unde lipsește; la mărcile reînnoite vechi („R…”) tipul era doar dedus (fără logo →
    # „Verbală”), deci fișa TMview are prioritate (ELECTRA 3R29570: „Combined”, logo alb-negru).
    if TM_FEATURE.get(d.get("markFeature") or "") and (not m.mark_type or app.startswith("R")):
        m.mark_type = TM_FEATURE[d["markFeature"]]
    if db is not None and d.get("markImageURI") and not m.has_image:
        st13 = re.search(r"/(RO[0-9A-Z]+)$", d["markImageURI"])
        if st13:
            _fetch_logo(db, m, st13.group(1))
            m.mark_type = TM_FEATURE.get(d.get("markFeature") or "") or m.mark_type
    if not m.vienna and d.get("viennaCodes"):
        m.vienna = ", ".join(str(v) for v in d["viennaCodes"])
    r0 = (d.get("representatives") or [{}])[0]
    if not m.representative and r0.get("fullName") and not _no_rep(r0["fullName"]):
        m.representative = r0["fullName"].strip()
        m.rep_norm = norm(m.representative)
        m.representative_address = ", ".join(p for p in [m.representative, (r0.get("fullAddress") or "").replace("\n", ", ")] if p)
    if d.get("markCurrentStatusCode") and not app.startswith("R"):
        _set_tm_status(m, d)                  # aceeași fișă — starea fără cerere în plus
    return found


def enrich_goods(limit: int = 1500) -> None:
    """Produsele și serviciile (511) mărcilor reînnoite vechi — listele de reînnoiri din BOPI dau
    doar clasele. Le luăm din fișa TMview (în română), prin aplicația de monitorizare."""
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import Text, cast, or_
    if goods_job["running"] or _tmview_paused() or _status_backlog():
        return
    goods_job.update(running=True, done=0, found=0)
    try:
        db = SessionLocal()
        try:
            cand = [(m.app_number, _stub_st13(m)) for m in db.query(Mark).filter(
                # „|gs2” = fișa TMview citită; „|gsf” = TMview a dat fișa goală (se reîncearcă de 3 ori).
                # + mărcile „|gsneed”: clase fără produse după o limitare recitită peste fișa înregistrată.
                # + „|needfix”: mărci din arhivă cu câmpuri lipsă (produse, adresă, dată, tip). Data publicării
                # cererii la mărcile din arhivă nu se mai caută (decizia utilizatorului, 12.11.2026).
                or_(Mark.app_number.like("R%"), Mark.tmview_checked.like("%|gsneed%"),
                    Mark.tmview_checked.like("%|needfix%")),
                ~Mark.tmview_checked.like("%|gs3%"),
                ~Mark.tmview_checked.like("%|gsf|gsf|gsf%")).order_by(
                # întâi cele fără produse deloc, apoi necitite, apoi cele cu fișa veche „|gs2” (câmpuri noi)
                (Mark.goods.is_(None) | cast(Mark.goods, Text).in_(["{}", "null"])).desc(),
                Mark.tmview_checked.like("%|gs2%").asc(),
                (Mark.name == "").asc(), Mark.tmview_checked.like("%|gsf%").asc()).limit(limit * 4)]
        finally:
            db.close()
        todo = [(a, s) for a, s in cand if s][:limit]

        def fetch(st13):
            # TMview (Imperva) dă des o fișă goală „{}” sub sarcină — reîncercăm de câteva ori, cu pauză.
            import time as _t
            d = None
            for i in range(3):
                try:
                    r = requests.get(f"{MONITOR_API}/api/tm-detail", params={"st13": st13}, timeout=120)
                    d = r.json() if r.status_code == 200 else None
                except Exception as e:
                    print(f"[GOODS] {st13}: {type(e).__name__}: {e}")
                    d = None
                if isinstance(d, dict) and d and "error" not in d:
                    return d
                _t.sleep(3 * (i + 1))
            return d if isinstance(d, dict) and "error" not in d else None

        from concurrent.futures import as_completed
        fails = 0
        db = SessionLocal()
        try:
            with ThreadPoolExecutor(max_workers=4) as ex:
                futs = {ex.submit(fetch, st13): (app, st13) for app, st13 in todo}
                for fut in as_completed(futs):
                    app, st13 = futs[fut]
                    d = fut.result()
                    if not d:
                        # TMview blochează (Imperva) — ne oprim, ca să nu afectăm căutările din aplicația
                        # de monitorizare; continuăm la rularea următoare.
                        fails += 1
                        if fails >= 10:
                            print("[GOODS] TMview nu răspunde — pauză")
                            _tmview_backoff()
                            for f in futs:
                                f.cancel()
                            break
                        if d is None:
                            continue
                    else:
                        fails = 0
                    m = db.get(Mark, app)
                    if m is None:
                        continue
                    tc = m.tmview_checked or ""
                    if not d.get("goodAndServices") and not d.get("applicationNumber"):
                        # Fișă goală — TMview n-a răspuns de fapt; mai încercăm la rulările următoare.
                        m.tmview_checked = tc[:-4] + "|gsf|img" if tc.endswith("|img") else tc + "|gsf"
                        db.commit()
                        continue
                    if _apply_detail(m, d, app, tc, db):
                        goods_job["found"] += 1
                    tc = tc.replace("|gs2", "")
                    m.tmview_checked = tc[:-4] + "|gs3|img" if tc.endswith("|img") else tc + "|gs3"
                    goods_job["done"] += 1
                    db.commit()                                   # salvăm pe rând — progres vizibil
        finally:
            db.close()
    finally:
        goods_job.update(running=False, last=datetime.utcnow().isoformat() + "Z")


# Listele de reînnoiri din BOPI nu conțin denumirea. O luăm din TMview, după nr. de
# înregistrare, prin aplicația de monitorizare (are deja accesul la TMview).
MONITOR_API = os.environ.get("MONITOR_API", "https://web-production-c898f.up.railway.app")
enrich_job: Dict = {"running": False, "done": 0, "found": 0, "last": None}


def _regsearch(numbers: List[str], mode: str) -> Optional[Dict]:
    """Un lot de nr. de înregistrare căutat în TMview prin aplicația de monitorizare. Reîncearcă de
    2 ori (TMview / Imperva resetează uneori conexiunea); None dacă lotul n-a putut fi căutat."""
    import time
    for attempt in range(3):
        try:
            r = requests.get(f"{MONITOR_API}/api/tm-regsearch", timeout=600,
                             params={"numbers": ",".join(numbers), "mode": mode})
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and "error" not in data:
                    return data
                print(f"[ENRICH] {mode}: răspuns cu eroare: {str(data)[:200]}")
            else:
                print(f"[ENRICH] {mode}: HTTP {r.status_code} {r.text[:200]}")
        except Exception as e:
            print(f"[ENRICH] {mode}: {type(e).__name__}: {e}")
        time.sleep(15 * (attempt + 1))
    return None


def _apply_tmview_hit(db, m: Mark, t: Dict, today: str) -> None:
    if not m.name:                       # o denumire din tabelele BOPI rămâne
        m.name = (t.get("tmName") or "").strip()
        m.name_norm = norm(m.name)
    m.filing_date = m.filing_date or (t.get("applicationDate") or "")[:10]
    if not m.classes and t.get("niceClass"):
        m.classes = sorted(int(c) for c in t["niceClass"] if str(c).isdigit())
    if not m.holder and t.get("applicantName"):
        m.holder = t["applicantName"][0]
        m.holder_norm = norm(m.holder)
    m.mark_type = ("Combinată" if m.has_image else "Verbală") if m.name else m.mark_type
    st13 = t.get("ST13") or ""
    # Și fără markImageURI: o marcă fără denumire în TMview e figurativă — încercăm logo-ul.
    if st13 and not m.has_image and (t.get("markImageURI") or not m.name):
        _fetch_logo(db, m, st13)
    ev = {"date": today, "bopi": "TMview", "chapter": "Denumire preluată din TMview",
          "detail": f"nr. depozit {t.get('applicationNumber') or ''}".strip(), "st13": st13}
    # Control: titularul din TMview ar trebui să semene cu cel din lista de reînnoiri.
    tv = norm((t.get("applicantName") or [""])[0])
    if m.holder and tv:
        a = {w for w in norm(m.holder).split() if len(w) > 2 and w not in ("srl", "sas", "s r l", "ltd", "inc")}
        b = {w for w in tv.split() if len(w) > 2}
        if a and b and not (a & b):
            ev["detail"] += f" · titular în TMview: {t['applicantName'][0]} (de verificat)"
            print(f"[ENRICH] titular diferit R{m.reg_number}: {m.holder!r} vs TMview {t['applicantName'][0]!r}")
    m.events = sorted((m.events or []) + [ev], key=lambda e: e["date"])


def enrich_renewed(limit: int = 600) -> None:
    if enrich_job["running"] or _tmview_paused():
        return
    enrich_job.update(running=True, done=0, found=0, failed_batches=0)
    try:
        today = date.today().isoformat()
        db = SessionLocal()
        try:
            # „|v2” = căutată cu nr. completat la 6 cifre și cu reîncercări. Cele căutate înainte (fără
            # |v2) se mai caută o dată; cele negăsite se recaută după 30 de zile (TMview se actualizează).
            stale = (date.today() - timedelta(days=30)).isoformat()
            todo = [m.reg_number for m in db.query(Mark).filter(
                Mark.app_number.like("R%"), (Mark.name == "") | (Mark.filing_date == "") | (Mark.filing_date == None),  # noqa: E711
                # NULL = marcă reînnoită nou intrată (din arhivă / buletine noi) — necăutată încă.
                Mark.tmview_checked.is_(None) | (Mark.tmview_checked == "") | ~Mark.tmview_checked.like("%|v2%") |
                (Mark.tmview_checked < stale)).order_by(Mark.tmview_checked.asc().nullsfirst()).limit(limit)]
        finally:
            db.close()

        def _ok(res):
            # Un rezultat valid are „total”; altfel (eroare / HTTP ≠ 200 la TMview) se reîncearcă.
            return isinstance(res, dict) and "total" in res and "error" not in res

        fails = 0
        for i in range(0, len(todo), 25):
            batch = todo[i:i + 25]
            # TMview are numerele de înregistrare RO pe cel puțin 6 cifre (018279).
            data = _regsearch([n.zfill(6) for n in batch], "registrationNumber")
            if data is None:
                enrich_job["failed_batches"] += 1
                fails += 1
                if fails >= 3:
                    print("[ENRICH] 3 loturi eșuate la rând — pauză")
                    _tmview_backoff()
                    break
                continue
            fails = 0
            db = SessionLocal()
            try:
                for reg in batch:
                    m = db.get(Mark, f"R{reg}")
                    if m is None:
                        continue
                    res = data.get(reg.zfill(6)) or data.get(reg) or {}
                    if not _ok(res):
                        continue                        # reîncercăm la rularea următoare
                    hits = res.get("hits") or []
                    m.tmview_checked = today + "|pad|v2|img"
                    if hits:
                        _apply_tmview_hit(db, m, hits[0], today)
                        enrich_job["found"] += 1
                    enrich_job["done"] += 1
                db.commit()
            finally:
                db.close()
    finally:
        enrich_job.update(running=False, last=datetime.utcnow().isoformat() + "Z")


# Mărcile vechi (depozit 000001–~056xxx, până la numerotarea „M 2001 …”) încetate înainte de 11/2001
# — prima arhivă BOPI publicată online — nu apar în niciun buletin disponibil (ex. 032709 GAZETA
# MATEMATICA, înregistrată 1999, expirată 2004). Le preluăm din TMview: la cerere și treptat, în fundal.
OLD_MAX = 57000
# REGULA (13.11.2026): marca se ia întotdeauna din buletinul OSIM (BOPI), cu toate datele de acolo —
# inclusiv din BOPI 10/2017–04/2019, ale căror fonturi fără tabel de caractere se citesc acum prin
# recunoașterea literelor (cidfix). TMview doar completează ce lipsește din buletin (stare actuală, logo,
# mandatar nou); direct din TMview vin numai mărcile fără niciun buletin online: numerotarea veche
# (înainte de 11/2001) și „M 2000 / M 2001” (TMview: „M 2000 02551”). Numerele deja în bază se sar.
OLD_M_MAX = 12000
OLD_SERIES = [("old", 0), ("M", 2000), ("M", 2001)]
# 21.11.2026 (aprobat de user): cererile 2002–2010 care nu apar în BOPI (respinse / retrase înainte de
# publicare, ~30.000 — proba: 20/20 găsite în TMview). Adăugate DUPĂ seriile de mai sus, ca cursorul
# existent (81001) să continue direct cu ele. Lungimea = cel mai mare nr. de cerere al anului + rezervă.
OLD_LATE = {2002: 7500, 2003: 8500, 2004: 12500, 2005: 14000, 2006: 15500, 2007: 12500, 2008: 12000,
            2009: 10500, 2010: 10000}
OLD_SERIES += [("M", y) for y in OLD_LATE]
# La cerere (căutare după nr.), marca lipsă se poate aduce din TMview și pentru acești ani.
OLD_ONDEMAND_YEARS = (2000, 2001, 2002, 2003, 2004, 2005, 2006, 2007, 2008, 2009, 2010, 2017, 2018, 2019)
OLD_M_YEARS = OLD_ONDEMAND_YEARS
_SPANS = [OLD_MAX if k == "old" else OLD_LATE.get(y, OLD_M_MAX) for k, y in OLD_SERIES]
OLD_END = sum(_SPANS)


def _old_key(i: int) -> str:
    """Poziția cursorului (1..OLD_END) → nr. de depozit: „M201705807”, „032709”…"""
    for (k, y), n in zip(OLD_SERIES, _SPANS):
        if i <= n:
            return str(i).zfill(6) if k == "old" else f"M{y}{i:05d}"
        i -= n
    return ""


def _span_end(i: int) -> int:
    """Ultima poziție a seriei în care cade i (un lot nu trece dintr-o serie în alta)."""
    acc = 0
    for n in _SPANS:
        acc += n
        if i <= acc:
            return acc
    return OLD_END


def _tm_app(key: str) -> str:
    return f"M {key[1:5]} {key[5:]}" if key.startswith("M") else key
OLD_CURSOR = "cursor:old-marks-v3"
old_job: Dict = {"running": False, "done": 0, "found": 0, "next": 0, "last": None,
                 "recent_done": []}       # ultimele 10 fișe scheletice completate (03.12.2026, cerere user)
SKEL_DONE_SINCE = "2026-11-13"           # importul rapid cu fișe scheletice a pornit pe 13.11.2026


def old_filing(exp: str, before: str) -> str:
    """Data depozitului dedusă din expirare (protecție 10 ani de la depozit, fiecare reînnoire +10):
    cu cât reînnoiri e nevoie ca depozitul să fie înaintea înregistrării (ISPH 008472: înreg. 1991,
    expiră 2018 → depus 1988)."""
    y = int(exp[:4]) - 10
    while before[:4].isdigit() and f"{y:04d}{exp[4:]}" > before and y > 1900:
        y -= 10
    return f"{y:04d}{exp[4:]}"


def _old_status(code: str) -> str:
    c = (code or "").lower()
    if "refus" in c or "reject" in c:
        return "Respinsă"
    if "withdraw" in c:
        return "Retrasă"
    if "filed" in c or "publish" in c or "examin" in c or "oppos" in c or "appeal" in c:
        return "Cerere publicată"
    return "Înregistrată"


def _create_old(db, num: str, t: Dict, d: Dict) -> Optional[Mark]:
    """O marcă veche din căutarea TMview (denumire, nr. înregistrare) + fișa ei (restul câmpurilor)."""
    key = num if num.startswith("M") else num.zfill(6)
    st13 = t.get("ST13") or "RO50000" + key.zfill(10)
    reg = (t.get("registrationNumber") or "").lstrip("0")
    stub = db.get(Mark, "R" + reg) if reg else None
    if stub is not None and _stub_st13(stub) in ("", st13):
        return None                        # marca reînnoită e deja în bază (R…), cu acest depozit
    if db.get(Mark, key) is not None:
        return None
    code = d.get("markCurrentStatusCode") or ""
    status = _old_status(code)
    exp = (d.get("expiryDate") or "")[:10]
    filing = (d.get("applicationDate") or "")[:10]
    if not filing and exp[:4].isdigit():
        filing = old_filing(exp, (d.get("registrationDate") or d.get("publicationDate") or "")[:10])
    holder = ((d.get("applicants_detail") or [{}])[0].get("name") or "").strip()
    name = (t.get("tmName") or "").strip()
    m = Mark(app_number=key, name=name, name_norm=norm(name), status=status,
             status_date=(d.get("registrationDate") or d.get("publicationDate") or "")[:10],
             filing_date=filing, reg_number=reg if status == "Înregistrată" else "",
             holder=holder, holder_norm=norm(holder), classes=[], goods={},
             tmview_checked=date.today().isoformat() + "|old|gs3",
             events=[{"date": (d.get("markCurrentStatusDate") or date.today().isoformat())[:10], "bopi": "TMview",
                      "chapter": (("Cerere lipsă din buletinele citite, preluată din TMview"
                                   if int(key[1:5]) in OLD_LATE else
                                   "Marcă preluată din TMview (buletinul BOPI nu poate fi citit)") if key.startswith("M")
                                  and int(key[1:5]) >= 2002 else "Marcă veche (înainte de BOPI online) preluată din TMview"),
                      "detail": f"nr. depozit {key}" + (f" · nr. marcă {reg}" if reg else ""), "st13": st13}])
    db.add(m)
    db.flush()
    _apply_detail(m, d, key, "", db)
    _set_tm_status(m, d)
    if not m.expiry_date and exp[:4].isdigit():
        m.expiry_date = exp
    if not m.mark_type:
        m.mark_type = "Combinată" if m.has_image else "Verbală"
    m.tmview_checked += "|img"
    return m


def _listify(v) -> List:
    return v if isinstance(v, list) else ([v] if v not in (None, "") else [])


def _create_skel(db, num: str, t: Dict) -> Optional[Mark]:
    """Varianta rapidă: marca intră direct din rezultatul căutării TMview (denumire, titular, clase, stare,
    depozit, expirare) — fără fișa completă; produsele, mandatarul și logo-ul se completează ulterior
    (_complete_skels)."""
    key = num if num.startswith("M") else num.zfill(6)
    st13 = t.get("ST13") or "RO50000" + key.zfill(10)
    reg = (t.get("registrationNumber") or "").lstrip("0")
    stub = db.get(Mark, "R" + reg) if reg else None
    if stub is not None and _stub_st13(stub) in ("", st13):
        return None
    if db.get(Mark, key) is not None:
        return None
    code = str(t.get("tradeMarkStatus") or "")
    status = _old_status(code) if code else ""
    exp = str(t.get("expiryDate") or "")[:10]
    filing = str(t.get("applicationDate") or "")[:10]
    if not filing and exp[:4].isdigit():
        filing = old_filing(exp, "")
    holder = "; ".join(str(h).strip() for h in _listify(t.get("applicantName")) if str(h).strip())
    classes = sorted({int(c) for c in re.findall(r"\d{1,2}", " ".join(map(str, _listify(t.get("niceClass")))))
                      if 1 <= int(c) <= 45})
    name = (t.get("tmName") or "").strip()
    m = Mark(app_number=key, name=name, name_norm=norm(name), status=status, status_date="",
             filing_date=filing, reg_number=reg if status == "Înregistrată" else "",
             holder=holder, holder_norm=norm(holder), holder_address=holder, classes=classes, goods={},
             expiry_date=exp if exp[:4].isdigit() and status == "Înregistrată" else "",
             tm_status=code, tm_status_date=date.today().isoformat(),
             mark_type="" if t.get("markImageURI") else ("Verbală" if name else ""),
             tmview_checked=date.today().isoformat() + "|old|skel",
             events=[{"date": date.today().isoformat(), "bopi": "TMview",
                      "chapter": (("Cerere lipsă din buletinele citite, preluată din TMview"
                                   if int(key[1:5]) in OLD_LATE else
                                   "Marcă preluată din TMview (buletinul BOPI nu poate fi citit)") if key.startswith("M")
                                  and int(key[1:5]) >= 2002 else "Marcă veche (înainte de BOPI online) preluată din TMview"),
                      "detail": f"nr. depozit {key}" + (f" · nr. marcă {reg}" if reg else "")
                                + " · date de bază, fișa completă urmează", "st13": st13}])
    db.add(m)
    db.flush()
    return m


def _finish_skel(m: Mark, d: Dict, a: str, db) -> None:
    """Fișa scheletică (marcă veche intrată doar cu datele de bază) completată din fișa TMview `d`."""
    code = d.get("markCurrentStatusCode") or ""
    if not m.status or (code and code.strip().lower() != "ended"):
        # Fișa dă starea exactă; cea din căutare („Ended”) e generică și intrase ca „Înregistrată”
        # (KARTEZIAN M 2003 05228: „Ended” în căutare, „Application refused” în fișă).
        m.status = _old_status(code)
    if m.status != "Înregistrată":
        m.reg_number, m.expiry_date = "", ""
        m.status_date = (d.get("markCurrentStatusDate") or "")[:10]
    if not m.reg_number and m.status == "Înregistrată":
        m.reg_number = re.sub(r"\D", "", str(d.get("registrationNumber") or "")).lstrip("0")
    m.status_date = m.status_date or (d.get("registrationDate") or d.get("publicationDate") or "")[:10]
    exp = (d.get("expiryDate") or "")[:10]
    if exp[:4].isdigit() and m.filing_date and not d.get("applicationDate"):
        m.filing_date = old_filing(exp, (d.get("registrationDate") or d.get("publicationDate") or "")[:10])
    _apply_detail(m, d, a, "", db)
    _set_tm_status(m, d)
    if not m.expiry_date and exp[:4].isdigit() and m.status == "Înregistrată":
        m.expiry_date = exp
    if not m.mark_type:
        m.mark_type = "Combinată" if m.has_image else "Verbală"
    m.events = [dict(e, detail=e["detail"].replace(" · date de bază, fișa completă urmează", ""))
                if "fișa completă urmează" in (e.get("detail") or "") else e for e in (m.events or [])]
    tc = m.tmview_checked or ""
    # „|scd”: fișă scheletică completată — se poate număra exact de acum încolo (03.12.2026). Nu „|sk…”
    # (filtrul %|sk% din _complete_skels ar relua-o), iar marcajul rămâne terminat în „|img”.
    m.tmview_checked = tc.replace("|skel", "|scd|gs3|img").replace("|skx", "|scd|gs3|img").replace("|skn", "|scd|gs3|img")
    old_job["recent_done"] = ([{"app": a, "name": m.name or "", "at": datetime.utcnow().isoformat(timespec="seconds") + "Z"}]
                              + old_job.get("recent_done", []))[:10]


SKEL_CHUNK = 10      # fișe per sesiune TMview (/api/tm-detail-batch în aplicația principală)
SKEL_PAUSE = 3.0     # secunde între fișe: mai încet, dar fără blocări Imperva (20.11: la 1 s bloca des)


# Fișe scheletice cerute de user în afara cozii — completate la prima rulare enrich_old, înaintea restului.
SKEL_NOW = ["042288", "M200300222"]       # 26.11.2026: EXPERT GSM; 01.12.2026: BLACK SEA CASPIAN SEA INITIATIVE


def _complete_skels(limit: int = 150, only: Optional[List[str]] = None) -> int:
    """Mărcile intrate cu datele de bază: fișa TMview completă (produse, mandatar, logo, date exacte)."""
    import time as _t
    db = SessionLocal()
    try:
        q = db.query(Mark.app_number).filter(Mark.tmview_checked.like("%|sk%"))
        todo = [a for (a,) in (q.filter(Mark.app_number.in_(only)) if only else
                               q.filter(Mark.tmview_checked.like("%|skel%"))).limit(limit)]
        if not only and len(todo) < limit:          # la final, încă o încercare pentru cele amânate (fără fișă TMview)
            todo += [a for (a,) in db.query(Mark.app_number).filter(Mark.tmview_checked.like("%|skx%"))
                     .limit(limit - len(todo))]
    finally:
        db.close()
    def _st13(m) -> str:
        # fișa scheletică fără ST13 în istoric: dedus din numărul de depozit
        return next((e.get("st13") for e in (m.events or []) if e.get("st13")), "") or "RO50000" + m.app_number.zfill(10)

    n = fails = 0
    got: Dict[str, Dict] = {}
    for idx, a in enumerate(todo):
        if _tmview_paused():
            break
        if idx % SKEL_CHUNK == 0:
            # Lotul următor dintr-o singură sesiune TMview (pagina principală o dată, apoi fișele pe rând).
            db = SessionLocal()
            try:
                ids = [_st13(m) for m in db.query(Mark).filter(Mark.app_number.in_(todo[idx:idx + SKEL_CHUNK]))]
            finally:
                db.close()
            got = {}
            try:
                r = requests.get(f"{MONITOR_API}/api/tm-detail-batch",
                                 params={"st13": ",".join(ids), "pause": SKEL_PAUSE}, timeout=60 * SKEL_CHUNK)
                if r.status_code == 200 and isinstance(r.json(), dict) and "error" not in r.json():
                    got = r.json()
            except Exception as e:
                print(f"[OLD] lot fișe: {type(e).__name__}")
        db = SessionLocal()
        try:
            m = db.get(Mark, a)
            st13 = _st13(m)
            d, net_err = got.get(st13), False
            if d is None:
                try:   # rezervă: fișa singură
                    r = requests.get(f"{MONITOR_API}/api/tm-detail", params={"st13": st13}, timeout=120)
                    d = r.json() if r.status_code == 200 else None
                    net_err = r.status_code >= 500 or r.status_code == 429
                except Exception as e:
                    net_err = True
                    print(f"[OLD] fișă {a}: {type(e).__name__}")
            # TMview blocat / timeout: aplicația principală răspunde 200 cu {"error": …} — nu e „fără fișă”.
            net_err = net_err or (isinstance(d, dict) and "error" in d)
            if not isinstance(d, dict) or not d.get("applicationNumber"):
                if not net_err:
                    # TMview răspunde, dar nu are fișa: marca trece la sfârșitul cozii (nu blochează restul).
                    if "|skx" in (m.tmview_checked or ""):
                        m.tmview_checked = m.tmview_checked.replace("|skx", "|skn")   # a doua oară: rămâne așa
                    m.tmview_checked = (m.tmview_checked or "").replace("|skel", "|skx")
                    db.commit()
                    print(f"[OLD] fișă {a}: fără fișă TMview ({st13}) — amânată")
                    continue
                # Eroare / timeout: marca trece la coadă (o fișă care cade mereu nu mai blochează începutul
                # cozii, ca în noaptea de 19–20.11); se reia la final. Trei erori la rând → pauză TMview.
                if "|skel" in (m.tmview_checked or ""):
                    m.tmview_checked = m.tmview_checked.replace("|skel", "|skx")
                    db.commit()
                fails += 1
                if fails >= 3:
                    _tmview_backoff()
                    break
                continue
            fails = 0
            _finish_skel(m, d, a, db)
            db.commit()
            n += 1
        except Exception as e:
            db.rollback()
            print(f"[OLD] fișă {a}: {type(e).__name__}: {e}")
        finally:
            db.close()
    old_job["completed"] = old_job.get("completed", 0) + n
    return n


def _old_known(hit: Dict) -> bool:
    """Marca e deja în bază ca reînnoită veche („R…”) cu acest depozit — fără fișa TMview în plus."""
    reg = (hit.get("registrationNumber") or "").lstrip("0")
    if not reg:
        return False
    db = SessionLocal()
    try:
        stub = db.get(Mark, "R" + reg)
        return stub is not None and _stub_st13(stub) in ("", hit.get("ST13") or "")
    finally:
        db.close()


def _old_lookup(numbers: List[str]) -> Dict[str, Optional[Dict]]:
    """Nr. vechi → rezultatul TMview exact (sau None dacă nu există); cheile lipsă = lot neverificat."""
    data = _regsearch([_tm_app(n) for n in numbers], "applicationNumber")
    out: Dict[str, Optional[Dict]] = {}
    if data is None:
        return out
    for n in numbers:
        res = data.get(_tm_app(n))
        if not isinstance(res, dict) or res.get("status") != 200:
            continue
        hit = next((x for x in (res.get("hits") or []) + (res.get("first") or [])
                    if re.sub(r"\s+", "", x.get("applicationNumber") or "").zfill(6) == n), None)
        out[n] = hit
    return out


def fetch_old(num: str) -> Optional[str]:
    """La cerere (căutare / deschidere după nr.): o marcă veche lipsă adusă imediat din TMview."""
    num = re.sub(r"\s+", "", num).upper()
    if re.fullmatch(r"M\d{9}", num):
        if int(num[1:5]) not in OLD_M_YEARS:
            return None
    else:
        num = num.lstrip("0").zfill(6)
        if not num.isdigit() or int(num) > OLD_MAX:
            return None
    hit = _old_lookup([num]).get(num)
    if not hit:
        # Poate fi nr. de marcă (înregistrare) vechi, nu de depozit (ex. 008472).
        data = _regsearch([num], "registrationNumber") or {}
        res = data.get(num) if isinstance(data.get(num), dict) else {}
        hit = next((x for x in (res.get("hits") or []) + (res.get("first") or [])
                    if (x.get("registrationNumber") or "").zfill(6) == num
                    and (x.get("applicationNumber") or "").isdigit()), None)
        if not hit:
            return None
        num = hit["applicationNumber"].zfill(6)
        if int(num) > OLD_MAX:
            return None
    try:
        r = requests.get(f"{MONITOR_API}/api/tm-detail", params={"st13": hit.get("ST13")}, timeout=60)
        d = r.json() if r.status_code == 200 else None
    except Exception as e:
        print(f"[OLD] {num}: {type(e).__name__}: {e}")
        return None
    if not isinstance(d, dict) or not d.get("applicationNumber"):
        return None
    db = SessionLocal()
    try:
        m = _create_old(db, num, hit, d)
        db.commit()
        if m is None:
            stub = db.get(Mark, num)
            return stub.app_number if stub else None
        return m.app_number
    finally:
        db.close()


GAP_CURSOR = "cursor:reg-gaps-v1"
GAP_FROM = 48000
# După seria recentă: numerele vechi 1–47.999 (mărci înregistrate până în 2001), cu cursor separat.
GAP_OLD_CURSOR = "cursor:reg-gaps-old-v1"
GAP_OLD_ON = False      # se pornește după ce se verifică forma nr. vechi în căutarea TMview


def _reg_gaps(after: int, old: bool = False) -> List[int]:
    """Nr. de înregistrare lipsă din bază (OSIM le dă la rând) de la `after` până la capătul seriei
    (old=True: de la `after` până la GAP_FROM)."""
    from collections import Counter
    db = SessionLocal()
    try:
        have = {int(r) for (r,) in db.query(Mark.reg_number).filter(Mark.reg_number != "")
                if (r or "").isdigit() and len(r) <= 6}
    finally:
        db.close()
    # Capătul seriei = ultimul nr. dintr-o mie bine populată (un nr. citit greșit nu lungește lista).
    per = Counter(i // 1000 for i in have)
    top = max((i for i in have if per[i // 1000] >= 300), default=0)
    if old:
        return [i for i in range(max(after, 1), GAP_FROM) if i not in have]
    return [i for i in range(max(after, GAP_FROM), top + 1) if i not in have]


def fill_reg_gaps(batches: int = 4) -> None:
    """Golurile din numerotare căutate în TMview după nr. mărcii: cererea din BOPI primește nr. de
    înregistrare (ex. M 2010 08424 → 113255); marca lipsă cu totul intră cu datele de bază.
    Întâi seria recentă (de la GAP_FROM), apoi numerele vechi 1–47.999."""
    db = SessionLocal()
    try:
        cur = db.get(SourceFile, GAP_CURSOR)
        after = int(cur.label) if cur and (cur.label or "").isdigit() else GAP_FROM
        cur_old = db.get(SourceFile, GAP_OLD_CURSOR)
        after_old = int(cur_old.label) if cur_old and (cur_old.label or "").isdigit() else 1
    finally:
        db.close()
    cursor, gaps = GAP_CURSOR, _reg_gaps(after)[:batches * 25]
    if not gaps and GAP_OLD_ON:
        cursor, gaps = GAP_OLD_CURSOR, _reg_gaps(after_old, old=True)[:batches * 25]
    old_job["gaps_next"] = gaps[0] if gaps else None
    today = date.today().isoformat()
    for i in range(0, len(gaps), 25):
        if _tmview_paused():
            return
        batch = [str(n).zfill(6) for n in gaps[i:i + 25]]
        data = _regsearch(batch, "registrationNumber") or {}
        # Ce a răspuns TMview, la rând, se păstrează; de la primul nr. fără răspuns lotul se reia.
        ok = []
        for n in batch:
            if not isinstance(data.get(n), dict) or data[n].get("status") != 200:
                break
            ok.append(n)
        blocked = len(ok) < len(batch)
        if not ok:
            _tmview_backoff()
            return
        db = SessionLocal()
        try:
            for num in ok:
                hit = next((x for x in data[num].get("hits") or []
                            if (x.get("registrationNumber") or "").zfill(6) == num), None)
                app = re.sub(r"\s+", "", (hit or {}).get("applicationNumber") or "").upper()
                key = app if re.fullmatch(r"M\d{9}", app) else app.zfill(6) if app.isdigit() else ""
                if not key:
                    continue
                m = db.get(Mark, key)
                if m is None:
                    m = _create_skel(db, key, hit)
                    if m is None:
                        continue
                    old_job["gaps_new"] = old_job.get("gaps_new", 0) + 1
                if not m.reg_number:
                    m.reg_number = num.lstrip("0")
                    if m.status in ("", "Cerere publicată", "Admisă la înregistrare"):
                        m.status = "Înregistrată"
                        m.expiry_date = m.expiry_date or expiry_of(m)
                    m.events = (m.events or []) + [{
                        "date": today, "bopi": "TMview", "chapter": "Nr. de înregistrare completat din TMview",
                        "detail": f"nr. marcă {m.reg_number} (nepublicat în buletinele OSIM citite)",
                        "st13": hit.get("ST13") or ""}]
                    old_job["gaps_reg"] = old_job.get("gaps_reg", 0) + 1
            db.merge(SourceFile(url=cursor, kind="cursor", label=str(int(ok[-1]) + 1), status="cursor"))
            db.commit()
        except Exception as e:
            db.rollback()
            print(f"[GAPS] {batch[0]}…: {type(e).__name__}: {e}")
            return
        finally:
            db.close()
        if blocked:
            _tmview_backoff()
            return


def _fill_names(limit: int = 100) -> None:
    """Mărci fără denumire (BOPI n-a putut fi citit / font cu codificare proprie; fișa TMview nu are denumirea):
    denumirea din căutarea TMview după nr. de depozit; fără denumire acolo → marcă figurativă, logo."""
    from sqlalchemy import or_
    from db import IS_PG
    db = SessionLocal()
    try:
        todo = [a for (a,) in db.query(Mark.app_number).filter(
            Mark.app_number.op("~")(r"^M\d{9}$") if IS_PG else Mark.app_number.like("M%"),
            Mark.name == "",
            or_(Mark.tmview_checked.is_(None), ~Mark.tmview_checked.like("%|nm%"))).order_by(
            Mark.has_image.asc(), Mark.tmview_checked.like("%|gname%").desc()).limit(limit)]
    finally:
        db.close()
    for i in range(0, len(todo), 25):
        batch = todo[i:i + 25]
        found = _old_lookup(batch)
        if not found:
            return
        db = SessionLocal()
        try:
            for a in batch:
                if a not in found:
                    continue
                m = db.get(Mark, a)
                hit = found[a] or {}
                name = (hit.get("tmName") or "").strip()
                if name:
                    m.name, m.name_norm = name, norm(name)
                    # „Figurativă” fusese dedus doar din lipsa denumirii: cu denumire + logo e combinată.
                    if m.mark_type in ("", None, "Figurativă"):
                        m.mark_type = "Combinată" if m.has_image else "Verbală"
                elif hit.get("ST13"):
                    _fetch_logo(db, m, hit["ST13"])
                m.tmview_checked = (m.tmview_checked or "") + "|nm"
                old_job["names"] = old_job.get("names", 0) + bool(name)
            db.commit()
        finally:
            db.close()


_EXP_CHAP = "În tabelul mărcilor care urmează să expire"
exp_job: Dict = {"running": False, "done": 0, "renewed": 0, "left": None, "last": None, "current": "",
                 "current_name": "", "renewed_marks": [], "fail": {}, "no_tmview": []}
_exp_failed_at: Dict[str, datetime] = {}
_exp_failed_n: Dict[str, int] = {}


def _check_expiring_tmview(limit: int = 100) -> bool:
    """O singură trecere (acceptată de user 23.11.2026): mărcile din tabelul „urmează să expire”, acum
    expirate, verificate în TMview — BOPI nu publică toate reînnoirile (ex. LIBERTATEA, CHE&CICO).
    Reînnoirea din TMview (expirare mai nouă, „Registered”) se adaugă în istoric. Secvențial, câte o fișă,
    3 s între ele. Întoarce True cât mai sunt mărci de verificat (completarea fișelor așteaptă)."""
    import time as _t
    from sqlalchemy import String, or_
    today = date.today().isoformat()
    db = SessionLocal()
    try:
        cand = db.query(Mark.app_number).filter(
            Mark.status == "Înregistrată", Mark.expiry_date < today, Mark.expiry_date != "",
            # JSON-ul e salvat cu diacriticele ca \\u…: se caută doar partea ASCII a mențiunii.
            Mark.events.cast(String).like("%care urmeaz%expire%"),
            or_(Mark.tmview_checked.is_(None), ~Mark.tmview_checked.like("%|exp1%")))
        exp_job["left"] = cand.count()
        exp_job["checked_total"] = db.query(Mark.app_number).filter(Mark.tmview_checked.like("%|exp1%")).count()
        from sqlalchemy import func as _f
        _yr = _f.substr(Mark.app_number, 1, 5)              # „M2006” etc.
        exp_job["left_by_year"] = dict(db.query(_yr, _f.count()).filter(cand.whereclause).group_by(_yr).order_by(_yr).all())
        exp_job["checked_by_year"] = dict(db.query(_yr, _f.count()).filter(
            Mark.tmview_checked.like("%|exp1%"), Mark.events.cast(String).like("%care urmeaz%expire%"))
            .group_by(_yr).order_by(_yr).all())
        exp_job["left_first"], exp_job["left_last"] = db.query(_f.min(Mark.app_number), _f.max(Mark.app_number)) \
            .filter(cand.whereclause).one()
        if not exp_job.get("seeded"):          # după un restart: reînnoirile găsite deja, din baza de date
            exp_job["seeded"] = True
            for a, nm, ex in db.query(Mark.app_number, Mark.name, Mark.expiry_date).filter(
                    Mark.tmview_checked.like("%|exp1%"),
                    Mark.events.cast(String).like("%nu apare %listele BOPI citite%")).order_by(Mark.app_number):
                exp_job["renewed_marks"].append(f"{a} {nm or ''} → {ex}")
            exp_job["renewed_marks"] = exp_job["renewed_marks"][-50:]
        # Mărcile la care TMview n-a dat fișa trec la coadă 6 ore — altfel aceleași mărci rămân în capul listei,
        # fiecare rulare se oprește pe ele (3 eșecuri → pauză TMview) și verificarea stă (2007, 28.11.2026).
        cut = datetime.utcnow() - timedelta(hours=6)
        todo = [a for (a,) in cand.order_by(Mark.app_number).limit(limit * 5)
                if _exp_failed_at.get(a, cut) <= cut][:limit]
        left_total = exp_job["left"]
    finally:
        db.close()
    if not todo:
        return bool(left_total)       # doar mărci amânate: se reîncearcă după 6 ore, fișele scheletice așteaptă
    exp_job.update(running=True, last=datetime.utcnow().isoformat() + "Z")
    # last_ok: o fișă sigur existentă pentru proba „TMview merge?” (FRIENDS DISTRICT), apoi ultima fișă bună.
    fails, run_fails, last_ok = 0, [], "RO50000M202411512"
    got: Dict[str, Dict] = {}
    try:
        for idx, app in enumerate(todo):
            if _tmview_paused():
                break
            if idx % SKEL_CHUNK == 0:
                # 30.11.2026: câte 10 fișe pe aceeași sesiune TMview (ca la fișele scheletice), nu o sesiune
                # nouă pentru fiecare marcă — de 2–3 ori mai repede. Fișa care lipsește din lot se cere singură.
                db = SessionLocal()
                try:
                    ids = [x for x in (_st13_of(mm) for mm in db.query(Mark).filter(
                        Mark.app_number.in_(todo[idx:idx + SKEL_CHUNK]))) if x]
                finally:
                    db.close()
                got = {}
                if ids:
                    try:
                        r = requests.get(f"{MONITOR_API}/api/tm-detail-batch",
                                         params={"st13": ",".join(ids), "pause": SKEL_PAUSE},
                                         timeout=60 * SKEL_CHUNK)
                        j = r.json() if r.status_code == 200 else None
                        if isinstance(j, dict) and "error" not in j:
                            got = j
                    except Exception as e:
                        print(f"[EXP] lot fișe: {type(e).__name__}")
            db = SessionLocal()
            try:
                m = db.get(Mark, app)
                st13 = _st13_of(m) if m else ""
                exp_job["current"], exp_job["current_name"] = app, (m.name or "") if m else ""
            finally:
                db.close()
            d = got.get(st13) if st13 else None
            if st13 and not (isinstance(d, dict) and "error" not in d and d):
                d = None
                try:
                    r = requests.get(f"{MONITOR_API}/api/tm-detail", params={"st13": st13}, timeout=60)
                    d = r.json() if r.status_code == 200 else None
                except Exception:
                    d = None
            if not isinstance(d, dict) or "error" in d or not st13:
                why = (str(d.get("error"))[:60] if isinstance(d, dict) else "fără răspuns") if st13 else "fără ST13"
                # Conexiune resetată / timeout (TMview, Imperva): reîncercare după o oră, nu după 6 —
                # în seara de 30.11 toate cele 464 de mărci rămase au căzut așa și verificarea a stat 6 ore.
                net = "RequestsError" in why or "Timeout" in why
                if not st13:
                    # Fără ST13 nu se poate căuta în TMview niciodată (ex. „R2”, înregistrare amestecată din
                    # tabelele BOPI, 01.12.2026): închisă ca verificată fără date TMview, altfel ține coada pe loc.
                    db = SessionLocal()
                    try:
                        mm = db.get(Mark, app)
                        if mm is not None:
                            mm.tmview_checked = (mm.tmview_checked or "") + "|exp1|expx"
                            db.commit()
                            exp_job["no_tmview"] = (exp_job.get("no_tmview") or []) + [app]
                    finally:
                        db.close()
                _exp_failed_at[app] = datetime.utcnow() - (timedelta(hours=5) if net else timedelta(0))
                exp_job["fail"][why] = exp_job["fail"].get(why, 0) + 1
                run_fails.append(app)
                fails += 1
                if fails >= 3:
                    # Trei la rând: TMview blocat sau doar mărci fără fișă? Proba pe ultima fișă bună.
                    ok = False
                    if last_ok:
                        try:
                            pr = requests.get(f"{MONITOR_API}/api/tm-detail", params={"st13": last_ok}, timeout=60)
                            pj = pr.json() if pr.status_code == 200 else None
                            ok = isinstance(pj, dict) and "error" not in pj and bool(pj)
                        except Exception:
                            ok = False
                    if not ok:
                        _tmview_backoff()
                        break
                    fails = 0                     # TMview merge: eșecurile țin de mărcile acelea
                else:
                    _t.sleep(3)
                    continue
            # TMview a răspuns → eșecurile de dinainte țin de mărcile acelea, nu de rețea.
            for a in run_fails:
                _exp_failed_n[a] = _exp_failed_n.get(a, 0) + 1
                if _exp_failed_n[a] >= 3:
                    # A treia oară fără fișă, cu TMview funcțional: verificată, fără date TMview.
                    db = SessionLocal()
                    try:
                        mm = db.get(Mark, a)
                        if mm is not None:
                            mm.tmview_checked = (mm.tmview_checked or "") + "|exp1|expx"
                            db.commit()
                            exp_job["no_tmview"] = (exp_job.get("no_tmview") or []) + [a]
                    finally:
                        db.close()
            run_fails = []
            if not isinstance(d, dict) or "error" in d or not st13:
                _t.sleep(3)
                continue
            last_ok = st13
            fails = 0
            db = SessionLocal()
            try:
                m = db.get(Mark, app)
                exp = (d.get("expiryDate") or "")[:10]
                st = d.get("markCurrentStatusCode") or ""
                if d and st:
                    if not m.tm_status:
                        m.tm_status, m.tm_status_date = st, (d.get("markCurrentStatusDate") or "")[:10]
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp) and exp > (m.expiry_date or "") and \
                            st.lower().startswith("regist"):
                        m.events = sorted((m.events or []) + [{"date": today, "bopi": "TMview", "chapter": "Reînnoire",
                                          "detail": f"valabilă până la {exp[8:10]}.{exp[5:7]}.{exp[:4]} (din TMview; "
                                                    "reînnoirea nu apare în listele BOPI citite)", "expiry": exp}],
                                          key=lambda e: e["date"])
                        m.expiry_date = exp
                        exp_job["renewed"] += 1
                        exp_job["renewed_marks"] = (exp_job["renewed_marks"] + [f"{app} {m.name or ''} → {exp}"])[-50:]
                        print(f"[EXP] {app}: reînnoită în TMview până la {exp}")
                m.tmview_checked = (m.tmview_checked or "") + "|exp1"
                db.commit()
                exp_job["done"] += 1
            finally:
                db.close()
            if st13 not in got:
                _t.sleep(3)
    finally:
        exp_job["running"] = False
    return True


def enrich_old(batches: int = 8) -> None:
    """Treptat, toate numerele vechi de depozit (loturi de 25 în căutarea TMview, apoi fișa fiecărei
    mărci găsite). Cursorul se păstrează în baza de date — reluarea continuă de unde a rămas."""
    import time as _t
    if old_job["running"] or status_job["running"] or _tmview_paused():
        return                                    # nu în paralel cu starea cererilor (TMview cedează)
    if job["running"]:
        # Citirea buletinelor poate dura ore (arhiva cererilor 2010–2021): denumirile lipsă se completează
        # din TMview și între timp (cereri mici, 100 pe rulare); importul vechi așteaptă.
        old_job["running"] = True
        try:
            fill_reg_gaps()
            _fill_names()
        finally:
            old_job["running"] = False
        return
    old_job.update(running=True, done=0, found=0)
    try:
        db = SessionLocal()
        try:
            cur = db.get(SourceFile, OLD_CURSOR)
            start = int(cur.label) if cur and (cur.label or "").isdigit() else 1
        finally:
            db.close()
        old_job["next"] = start
        if SKEL_NOW:
            _complete_skels(len(SKEL_NOW), only=SKEL_NOW)
        # Golurile din numerotare întâi: aduc mărci înregistrate lipsă (cele mai utile), apoi denumirile.
        fill_reg_gaps()
        _fill_names()
        if start > OLD_END:
            # Întâi verificarea mărcilor expirate din tabelul „urmează să expire” (o singură trecere),
            # apoi fișele complete — una după alta, nu în paralel.
            if _check_expiring_tmview(200):       # loturi de 10 fișe pe sesiune (30.11.2026)
                return
            if _status_phase_pending():
                return                            # întâi starea cererilor 2010–2021 (enrich_status), apoi fișele
            _complete_skels(300 if _weekend() else 150)
            return
        fails = 0
        for _ in range(batches * (2 if _weekend() else 1)):
            if start > OLD_END or _tmview_paused():
                break
            stop = min(start + 25, _span_end(start) + 1)
            idx = list(range(start, stop))
            nums = [_old_key(i) for i in idx]
            db = SessionLocal()
            try:
                have = {a for (a,) in db.query(Mark.app_number).filter(Mark.app_number.in_(nums))}
            finally:
                db.close()
            look = [n for n in nums if n not in have]
            found = _old_lookup(look) if look else {}
            if look and not found:
                fails += 1
                if fails >= 3:
                    print("[OLD] TMview nu răspunde — pauză")
                    _tmview_backoff()
                    break
                continue
            fails = 0
            ok = True
            for n in look:
                if n not in found:
                    ok = False                    # rezultat lipsă — lotul se reia
                    continue
                hit = found[n]
                if not hit or _old_known(hit):
                    continue
                db = SessionLocal()
                try:
                    if _create_skel(db, n, hit) is not None:
                        old_job["found"] += 1
                    db.commit()
                except Exception as e:
                    db.rollback()
                    print(f"[OLD] {n}: {type(e).__name__}: {e}")
                    ok = False
                finally:
                    db.close()
                old_job["done"] += 1
            if not ok:
                break                             # cursorul rămâne pe lot; se reia la rularea următoare
            start = idx[-1] + 1
            db = SessionLocal()
            try:
                db.merge(SourceFile(url=OLD_CURSOR, kind="cursor", label=str(start), status="cursor"))
                db.commit()
            finally:
                db.close()
            old_job["next"] = start
    finally:
        old_job.update(running=False, last=datetime.utcnow().isoformat() + "Z")
