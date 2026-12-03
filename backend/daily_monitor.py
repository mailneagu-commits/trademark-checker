"""
Monitorizarea zilnică pe buletine: pentru o zi aleasă, descarcă buletinul OSIM (BOPI) și buletinul
EUIPO, compară fiecare marcă publicată cu tot portofoliul (mărcile din lista de monitorizare) și
salvează în DB conflictele găsite — afișate apoi în tabelele „Results” / „Conflicts” pe zile.

Regula de conflict (stabilită cu utilizatorul):
  • scor de similaritate ≥ pragul mărcii din portofoliu (`monitor_like`, implicit 0.55 —
    MONITOR_MIN_LIKE); scorul = maximul dintre metoda veche (textual+fonetic) și scorul compus
    din composite_similarity.py (nucleu fără afixe, subșir comun, includere, trigrame)
    ȘI cel puțin o clasă Nisa comună; SAU
  • un cuvânt identic cu un cuvânt din marca monitorizată (NOIR ↔ N NOIR COFFEE ROASTERS)
    ȘI cel puțin o clasă Nisa comună — cuvintele generice / descriptive nu contează; SAU
  • marcă identică (scor 1), indiferent de clase; SAU
  • o marcă dintr-un singur cuvânt, cuprins identic în cealaltă (VELORA ↔ V VELORA TRAVEL) —
    tratată ca marca identică: scor 1, indiferent de clase; SAU
  • cel puțin două cuvinte identice în ambele mărci (cuvintele scurte contează, de ex. „CE FACEM” ↔
    „CE FACEM AZI?”; cel puțin unul distinctiv), indiferent de clase.

Rulează automat în fiecare zi lucrătoare după 15:00 (ora României), după ce apar buletinele, și
manual din pagina Monitorizare, pentru orice dată.
"""
from __future__ import annotations

import asyncio
import re
import unicodedata
from datetime import date as date_type, datetime
from typing import Dict, List, Optional

from db import SessionLocal
from monitor_models import MonitorConflict, MonitorRun, WatchItem

import os

# Pragul minim de afișare (configurabil prin MONITOR_MIN_LIKE); o marcă monitorizată poate avea prag propriu.
DEFAULT_MONITOR_LIKE = float(os.environ.get("MONITOR_MIN_LIKE", "0.55"))
SOURCES = ("osim", "euipo")          # zilnic
ALL_SOURCES = ("osim", "euipo", "wipo")  # + gazeta WIPO (săptămânal, joia)

_MIN_LIKE_KEY = "monitor_min_like"


def min_like() -> float:
    """Pragul minim de afișare: setat din pagina Monitorizare (app_state), altfel MONITOR_MIN_LIKE / 0.55."""
    try:
        from monitor_models import AppState
        db = SessionLocal()
        try:
            row = db.get(AppState, _MIN_LIKE_KEY)
            v = (row.value or {}).get("value") if row else None
            return float(v) if v is not None else DEFAULT_MONITOR_LIKE
        finally:
            db.close()
    except Exception:
        return DEFAULT_MONITOR_LIKE


def set_min_like(value: float) -> float:
    from monitor_models import AppState
    value = round(min(max(float(value), 0.3), 1.0), 2)
    db = SessionLocal()
    try:
        row = db.get(AppState, _MIN_LIKE_KEY)
        if row is None:
            row = AppState(key=_MIN_LIKE_KEY)
            db.add(row)
        row.value = {"value": value}
        row.updated_at = datetime.utcnow()
        db.commit()
    finally:
        db.close()
    return value


# Starea rulării curente (una singură odată) — pentru bara de progres din pagină.
_job: Dict = {"running": False}


def _norm_identity(name: str) -> str:
    t = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", t)


# Cuvinte care nu fac o marcă distinctivă — un cuvânt comun dintre acestea nu e conflict.
GENERIC_WORDS = {
    "the", "and", "for", "with", "von", "der", "die", "das", "les", "des", "del", "della", "los", "las",
    "din", "pentru", "sau", "cel", "cea", "cei", "lui", "noi",
    "srl", "pfa", "ltd", "llc", "inc", "gmbh", "sas", "spa", "company", "group", "grup", "holding",
    "international", "romania", "romanian", "europe", "european", "global", "world", "new", "best",
    "premium", "original", "classic", "plus", "pro", "max", "super", "top", "smart", "line", "style",
    "coffee", "cafe", "caffe", "roasters", "roastery", "shop", "store", "market", "bar", "bistro",
    "restaurant", "pizza", "food", "foods", "home", "house", "studio", "center", "centre", "centrul",
    "clinic", "clinica", "medical", "pharma", "beauty", "fashion", "design", "concept", "solutions",
    "services", "service", "consulting", "academy", "school", "club", "events", "media", "tech",
    "digital", "online", "auto", "construct", "imobiliare", "brand", "made", "since", "est",
}


def _words(name: str) -> set:
    t = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return {w for w in re.split(r"[^a-z0-9]+", t) if len(w) >= 3 and not w.isdigit() and w not in GENERIC_WORDS}


def _tokens(name: str) -> set:
    """Toate cuvintele mărcii (de la 2 litere, fără cele generice) — pentru regula celor două cuvinte
    identice, unde contează și cuvintele scurte („CE FACEM” ↔ „CE FACEM AZI?”)."""
    t = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return {w for w in re.split(r"[^a-z0-9]+", t) if len(w) >= 2 and not w.isdigit() and w not in GENERIC_WORDS}


def _single_word_hit(a: str, b: str) -> set:
    """Cuvântul unei mărci dintr-un singur cuvânt (distinctiv), cuprins identic în cealaltă marcă —
    în oricare sens: VELORA ↔ V VELORA TRAVEL. Mulțime goală dacă nu e cazul."""
    for one, other in ((a, b), (b, a)):
        t = unicodedata.normalize("NFKD", one or "").encode("ascii", "ignore").decode().lower()
        tokens = [w for w in re.split(r"[^a-z0-9]+", t) if w]
        if len(tokens) == 1 and _words(one) and _words(one) <= _words(other):
            return _words(one)
    return set()


_current_min = DEFAULT_MONITOR_LIKE


def _watch_snapshot(item: WatchItem) -> Dict:
    return {
        "name":               item.trademark_name,
        "classes":            [str(c) for c in (item.nice_classes or [])],
        "holder":             item.holder_name or "",
        "portfolio":          item.portfolio or "",
        "origin_office":      item.origin_office or "",
        "application_number": item.application_number or "",
        "monitor_like":       item.monitor_like if item.monitor_like is not None else _current_min,
        "reference_image":    item.reference_image or "",
    }


def _norm_app(num) -> str:
    """Nr. de depozit comparabil: „M 2026 10421” = „M202610421”, „019406318” = „19406318”."""
    return re.sub(r"[^A-Z0-9]", "", str(num or "").upper()).lstrip("0")


def compute_conflicts(marks: List[Dict], items: List[WatchItem]) -> List[Dict]:
    """Perechile (marcă din buletin, marcă din portofoliu) care respectă regula de conflict.
    CPU-bound (rapidfuzz + fonetic) — se apelează într-un executor."""
    from monitor_service import _similarity
    from scrapers.bulletin_store import _classes

    import composite_similarity as cs
    global _current_min
    _current_min = default_min = min_like()

    mark_prep: Dict[str, Dict] = {}
    rows: List[Dict] = []
    for item in items:
        name = (item.trademark_name or "").strip()
        if not name:
            continue
        threshold = item.monitor_like if item.monitor_like is not None else default_min
        watch_classes = {str(c) for c in (item.nice_classes or [])}
        watch_norm = _norm_identity(name)
        own_app = _norm_app(item.application_number)
        analysis = _similarity.analyze(name, marks, item.nice_classes or [], user_offices=item.offices)
        # Metoda existentă (textual 70% + fonetic 30%, scorul brut, fără bonusurile din verificarea
        # manuală — acolo ar face din orice „RESTAURANT …” un conflict), pe nr. de depozit.
        existing: Dict[str, float] = {}
        for key in ("conflicts", "similar", "expired_conflicts", "expired_similar"):
            for entry in analysis.get(key, []):
                app = str(entry.get("applicationNumber") or "")
                if app and app not in existing:
                    sim = entry["similarity"]
                    existing[app] = round((sim["textual_score"] * 0.70 + sim["phonetic_score"] * 0.30) / 100.0, 4)
        watch_prep = cs.prepare(name)
        seen = set()
        for m in marks:
            app = str(m.get("applicationNumber") or "")
            if not app or app in seen:
                continue
            # Marca din buletin e chiar marca din portofoliu (același nr. de depozit): apare și ea, ca
            # „marcă proprie” — userul (21.11.2026) vrea s-o vadă, ca dovadă că monitorizarea o prinde.
            own = bool(own_app) and _norm_app(app) == own_app
            tm = m.get("tmName") or ""
            identical = own or (bool(watch_norm) and _norm_identity(tm) == watch_norm)
            single = set() if identical else _single_word_hit(name, tm)
            # Scorul compus = maximul dintre metoda existentă și metodele din composite_similarity.
            like, method = existing.get(app, 0.0), "existenta"
            if app not in mark_prep:
                mark_prep[app] = cs.prepare(tm)
            comp, comp_method = cs.composite(watch_prep, mark_prep[app])
            if comp > like:
                like, method = comp, comp_method
            if own:
                like, method = 1.0, "marca_proprie"
            elif identical:
                like, method = 1.0, "identica"
            elif single:
                like, method = 1.0, "cuvant_cuprins"
            overlap = watch_classes & set(_classes(m))
            if not (identical or single or (overlap and like >= threshold)):
                continue
            seen.add(app)
            snap = _watch_snapshot(item)
            snap["method"] = method
            if single:
                snap["common_words"] = sorted(single)
            rows.append({"application_number": app, "watch_item_id": item.id,
                         "like": round(min(like, 1.0), 2), "identical": identical,
                         "watch": snap})
        # Cuvânt identic cu un cuvânt din marca monitorizată + o clasă comună — oricât de mic ar fi
        # scorul de ansamblu („NOIR” față de „N NOIR COFFEE ROASTERS”). Dacă una dintre mărci are un
        # singur cuvânt, cuprins identic în cealaltă, e tratată ca identică: scor 1, fără clasă comună.
        watch_words = _words(name)
        if watch_words:
            from rapidfuzz import fuzz
            for m in marks:
                app = str(m.get("applicationNumber") or "")
                if not app or app in seen or (own_app and _norm_app(app) == own_app):
                    continue
                common = watch_words & _words(m.get("tmName") or "")
                if not common:
                    continue
                single = _single_word_hit(name, m.get("tmName") or "")
                # Două (sau mai multe) cuvinte identice, dintre care cel puțin unul distinctiv —
                # conflict și fără clasă comună.
                same = _tokens(name) & _tokens(m.get("tmName") or "")
                if len(same) >= 2:
                    common = same
                if not single and len(same) < 2 and not (watch_classes & set(_classes(m))):
                    continue
                seen.add(app)
                like = 1.0 if single else round(fuzz.token_set_ratio(_norm_identity(name), _norm_identity(m.get("tmName") or "")) / 100.0, 2)
                rows.append({"application_number": app, "watch_item_id": item.id,
                             "like": min(like, 1.0), "identical": False,
                             "watch": {**_watch_snapshot(item), "common_words": sorted(common),
                                       "method": "cuvant_cuprins" if single else "cuvant_comun"}})
    rows.sort(key=lambda r: -r["like"])
    return rows


def _set_run(source: str, day: str, **fields) -> None:
    db = SessionLocal()
    try:
        run = db.query(MonitorRun).filter_by(source=source, bulletin_date=day).first()
        if run is None:
            run = MonitorRun(source=source, bulletin_date=day)
            db.add(run)
        for k, v in fields.items():
            setattr(run, k, v)
        db.commit()
    finally:
        db.close()


def _save_conflicts(source: str, day: str, rows: List[Dict]) -> None:
    db = SessionLocal()
    try:
        db.query(MonitorConflict).filter_by(source=source, bulletin_date=day).delete()
        for r in rows:
            db.add(MonitorConflict(source=source, bulletin_date=day, **r))
        db.commit()
    finally:
        db.close()


def _fetch(source: str, td: date_type):
    if source == "wipo":
        from scrapers.wipo_gazette import fetch_wipo_for_date
        return fetch_wipo_for_date(td)
    if source == "osim":
        from scrapers.osim_bulletin import fetch_osim_for_date
        return fetch_osim_for_date(td)
    from scrapers.euipo_bulletin import fetch_euipo_for_date
    # Fără PDF la rularea principală (15–30 MB, minute întregi): mărcile vin din API-ul EUIPO;
    # adresele din PDF se completează după (vezi _merge_euipo_addresses).
    return fetch_euipo_for_date(td, skip_pdf_download=True)


def _merge_euipo_addresses(day: str) -> int:
    """API-ul EUIPO nu dă adresele solicitantului/reprezentantului; le luăm din PDF-ul buletinului
    (codurile 731 / 740) și le adăugăm mărcilor salvate. Întoarce câte mărci au primit adresă."""
    import json
    import os
    from scrapers.euipo_bulletin import (CACHE_DIR, _date_slug, _download_bulletin,
                                         _find_bulletin_for_date, _parse_bulletin_pdf)
    from monitor_models import BulletinMark

    td = date_type.fromisoformat(day)
    slug = _date_slug(td)
    addr_path = os.path.join(CACHE_DIR, f"{slug}.addresses.json")
    addresses: Optional[Dict] = None
    if os.path.exists(addr_path):
        try:
            with open(addr_path) as f:
                addresses = json.load(f)
        except Exception:
            addresses = None
    if addresses is None:
        bulletin = _find_bulletin_for_date(td)
        if not bulletin or bulletin["date"] != td:
            return 0
        local, err = _download_bulletin(bulletin["value"], slug)
        if not local:
            print(f"[DAILY] PDF EUIPO {day} indisponibil: {err}")
            return 0
        addresses = {m["applicationNumber"]: {"applicantAddress": m.get("applicantAddress", ""),
                                              "representativeAddress": m.get("representativeAddress", "")}
                     for m in _parse_bulletin_pdf(local)}
        with open(addr_path, "w") as f:
            json.dump(addresses, f, ensure_ascii=False)
        try:
            os.remove(local)           # PDF-ul e mare; ne trebuie doar adresele
        except OSError:
            pass

    db = SessionLocal()
    n = 0
    try:
        for row in db.query(BulletinMark).filter_by(source="euipo", bulletin_date=day):
            a = addresses.get(row.application_number)
            if not a or not (a.get("applicantAddress") or a.get("representativeAddress")):
                continue
            data = dict(row.data or {})
            if data.get("applicantAddress") == a.get("applicantAddress") and \
                    data.get("representativeAddress") == a.get("representativeAddress"):
                continue
            data.update({k: v for k, v in a.items() if v})
            row.data = data
            n += 1
        db.commit()
    finally:
        db.close()
    return n


def _prefetch_euipo_images(day: str) -> int:
    """Logo-urile mărcilor EUIPO vin din API la prima afișare (~0,3 s fiecare); le aducem și le
    salvăm în DB de la rulare, ca tabelele Results / Conflicts să se deschidă imediat."""
    from fastapi import HTTPException
    from routes.monitor import get_bulletin_image
    from scrapers import bulletin_store
    from monitor_models import BulletinMark

    db = SessionLocal()
    try:
        apps = [r.application_number for r in db.query(BulletinMark).filter_by(source="euipo", bulletin_date=day)
                if (r.data or {}).get("markImageURI")]
    finally:
        db.close()
    n = 0
    for app in apps:
        if bulletin_store.has_image("euipo", app):
            continue
        try:
            get_bulletin_image("euipo", app)
            n += 1
        except HTTPException:
            pass
    return n


def _euipo_no_bulletin_reason(td: date_type) -> str:
    """De ce nu există buletin EUIPO la data asta — după lista oficială de buletine (COPLA):
    zi în care EUIPO nu publică (sărbătoare / zi de închidere) sau buletin încă nepublicat."""
    try:
        from scrapers.euipo_bulletin import _fetch_bulletin_list
        dates = sorted({b["date"] for b in _fetch_bulletin_list(td.year)})
    except Exception:
        return ""
    if not dates or td in dates:
        return ""
    if td > dates[-1]:
        return f"Buletinul EUIPO din {td:%d.%m.%Y} nu a fost publicat încă (ultimul publicat: {dates[-1]:%d.%m.%Y})."
    prev = max((d for d in dates if d < td), default=None)
    nxt = min(d for d in dates if d > td)
    near = ", ".join(f"{d:%d.%m.%Y}" for d in (prev, nxt) if d)
    return (f"EUIPO nu a publicat buletin pe {td:%d.%m.%Y} (zi nelucrătoare la EUIPO). "
            f"Buletinele din jur: {near}.")


async def run_daily_monitor(date_str: str, sources=SOURCES, trigger: str = "manual") -> Dict:
    """Rulează monitorizarea pentru buletinele din `date_str` (ultima zi lucrătoare ≤ data)."""
    from routes.monitor import _bulletin_day, _load_bulletin_marks, _persist_bulletin

    if _job.get("running"):
        return {"status": "already_running", **_job}
    td = date_type.fromisoformat(date_str)
    if td.weekday() >= 5:
        # Sâmbăta și duminica nu se face monitorizare (nici automată, nici manuală).
        return {"status": "weekend", "date": date_str}
    loop = asyncio.get_event_loop()
    _job.clear()
    _job.update({"running": True, "date": date_str, "trigger": trigger, "sources": {},
                 "started_at": datetime.utcnow().isoformat() + "Z"})
    summary: Dict = {}
    try:
        db = SessionLocal()
        try:
            items = db.query(WatchItem).filter(WatchItem.active == True).all()  # noqa: E712
            for it in items:           # încărcăm coloanele înainte de închiderea sesiunii
                _ = (it.trademark_name, it.nice_classes, it.offices, it.monitor_like, it.portfolio)
            db.expunge_all()
        finally:
            db.close()

        for source in sources:
            day = _bulletin_day(source, td)
            state = _job["sources"][source] = {"day": day, "phase": "descărcare buletin"}
            _set_run(source, day, status="running", trigger=trigger, message="",
                     started_at=datetime.utcnow(), finished_at=None)
            try:
                marks, info = await loop.run_in_executor(None, _fetch, source, td)
                if not marks:
                    msg = info.get("error") or "Buletinul nu a fost publicat (încă) pentru această zi."
                    if source == "euipo":
                        msg = await loop.run_in_executor(None, _euipo_no_bulletin_reason, td) or msg
                    _set_run(source, day, status="no_bulletin", results=0, conflicts=0,
                             message=msg, finished_at=datetime.utcnow())
                    state.update({"phase": "fără buletin", "message": msg})
                    summary[source] = {"day": day, "status": "no_bulletin", "message": msg}
                    continue
                if source == "wipo":
                    from scrapers import bulletin_store
                    await loop.run_in_executor(None, bulletin_store.save_bulletin_marks, "wipo", day, marks)
                else:
                    await loop.run_in_executor(None, _persist_bulletin, source, date_str)
                marks = await loop.run_in_executor(None, _load_bulletin_marks, source, date_str)
                state.update({"phase": f"comparare {len(marks)} mărci × {len(items)} din portofoliu"})
                rows = await loop.run_in_executor(None, compute_conflicts, marks, items)
                await loop.run_in_executor(None, _save_conflicts, source, day, rows)
                _set_run(source, day, status="ok", results=len(marks), conflicts=len(rows),
                         watch_count=len(items), finished_at=datetime.utcnow())
                state.update({"phase": "gata", "results": len(marks), "conflicts": len(rows)})
                summary[source] = {"day": day, "status": "ok", "results": len(marks), "conflicts": len(rows)}
            except Exception as e:
                import traceback
                traceback.print_exc()
                msg = f"{type(e).__name__}: {e}"
                _set_run(source, day, status="error", message=msg, finished_at=datetime.utcnow())
                state.update({"phase": "eroare", "message": msg})
                summary[source] = {"day": day, "status": "error", "message": msg}

        if summary.get("euipo", {}).get("status") == "ok":
            _job["sources"]["euipo"]["phase"] = "gata (se completează adresele din PDF…)"
            try:
                n = await loop.run_in_executor(None, _merge_euipo_addresses, summary["euipo"]["day"])
                print(f"[DAILY] Adrese EUIPO completate din PDF: {n}")
            except Exception as e:
                print(f"[DAILY] Adrese EUIPO din PDF: {type(e).__name__}: {e}")
            _job["sources"]["euipo"]["phase"] = "gata (se salvează logo-urile…)"
            try:
                n = await loop.run_in_executor(None, _prefetch_euipo_images, summary["euipo"]["day"])
                print(f"[DAILY] Logo-uri EUIPO salvate: {n}")
            except Exception as e:
                print(f"[DAILY] Logo-uri EUIPO: {type(e).__name__}: {e}")
            _job["sources"]["euipo"]["phase"] = "gata"
    finally:
        _job["running"] = False
        _job["finished_at"] = datetime.utcnow().isoformat() + "Z"
        _job["summary"] = summary
    print(f"[DAILY] {date_str} ({trigger}): {summary}")
    return {"status": "done", "summary": summary}


def job_status() -> Dict:
    return dict(_job)


def needs_auto_run(source: str, day: str) -> bool:
    """Rularea automată se reia (la fiecare oră, până seara) cât timp buletinul zilei nu a fost
    găsit; o rulare reușită nu se mai repetă automat."""
    db = SessionLocal()
    try:
        run = db.query(MonitorRun).filter_by(source=source, bulletin_date=day).first()
        if run is not None and run.status == "running" and not _job.get("running"):
            # Rămasă „running” fără nicio rulare în curs în proces: întreruptă (repornire server) —
            # se reia (03.12.2026: EUIPO 02.12 și WIPO 03.12 rămăseseră blocate, fără reîncercare).
            return True
        return run is None or run.status not in ("ok", "running")
    finally:
        db.close()


def mark_interrupted_runs() -> int:
    """La pornirea serverului nicio rulare nu e în curs: cele rămase „running” au fost întrerupte de
    repornire. Trec pe „error”, cu mesaj — vizibile în pagină, reluate automat (ziua curentă) sau manual."""
    db = SessionLocal()
    try:
        runs = db.query(MonitorRun).filter_by(status="running").all()
        for run in runs:
            run.status = "error"
            run.message = ("Rulare întreruptă (serverul a repornit în timpul ei) — se reia automat în ziua "
                           "buletinului; pentru zilele trecute, rulați manual.")
            run.finished_at = datetime.utcnow()
        db.commit()
        if runs:
            print(f"[DAILY] Rulări întrerupte marcate ca eroare: "
                  f"{[(r.source, r.bulletin_date) for r in runs]}")
        return len(runs)
    finally:
        db.close()
