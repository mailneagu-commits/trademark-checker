"""
Monitorizarea zilnică pe buletine — pornire manuală (cu dată aleasă), starea rulării, lista
rulărilor pe zile / ani și tabelele „Results” / „Conflicts” ale unei zile.
"""
import asyncio
from collections import defaultdict
from datetime import date as date_type
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from db import get_db
from monitor_models import BulletinMark, MonitorConflict, MonitorRun, WatchItem

router = APIRouter(prefix="/api/monitor/daily", tags=["daily-monitor"])


def _check_source(source: str) -> str:
    if source not in ("osim", "euipo", "wipo"):
        raise HTTPException(400, "Sursa trebuie să fie osim, euipo sau wipo.")
    return source


@router.get("/settings")
def daily_settings():
    import daily_monitor
    return {"min_like": daily_monitor.min_like()}


@router.post("/settings")
def set_daily_settings(min_like: float):
    import daily_monitor
    return {"min_like": daily_monitor.set_min_like(min_like)}


@router.post("/run")
async def start_daily_run(date: Optional[str] = None, source: str = "both"):
    import daily_monitor
    try:
        td = date_type.fromisoformat(date) if date else date_type.today()
    except ValueError:
        raise HTTPException(400, f"Dată invalidă: {date}. Formatul este YYYY-MM-DD.")
    if td > date_type.today():
        raise HTTPException(400, "Data nu poate fi în viitor.")
    if td.weekday() >= 5:
        raise HTTPException(400, f"{td:%d.%m.%Y} este {'sâmbătă' if td.weekday() == 5 else 'duminică'} — "
                                 "în weekend nu se face monitorizare. Alege o zi lucrătoare.")
    sources = (daily_monitor.SOURCES if source == "both" else daily_monitor.ALL_SOURCES if source == "all"
               else (_check_source(source),))
    if daily_monitor.job_status().get("running"):
        return {"status": "already_running", "job": daily_monitor.job_status()}
    asyncio.ensure_future(daily_monitor.run_daily_monitor(td.isoformat(), sources, trigger="manual"))
    await asyncio.sleep(0.2)
    return {"status": "started", "job": daily_monitor.job_status()}


@router.get("/status")
def daily_status():
    import daily_monitor
    return daily_monitor.job_status()


_TM_REPS: Dict[str, tuple] = {}


def _tmview_reps(source: str) -> Dict[str, List[str]]:
    """Nr. depozit → reprezentanții din fișa TMview (cache-ul de detalii al buletinelor). Recitit doar
    când fișierul se schimbă."""
    import os
    from scrapers import bulletin_enrich as be
    if source not in ("osim", "euipo"):
        return {}
    path = be._cache_path(source)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    hit = _TM_REPS.get(source)
    if hit and hit[0] == mtime:
        return hit[1]
    prefix = {"osim": "RO50000", "euipo": "EM500000"}[source]
    out: Dict[str, List[str]] = {}
    for st13, entry in be._load_cache(source).items():
        reps = [(r.get("fullName") or r.get("name") or r.get("organizationName") or "").strip()
                for r in (((entry or {}).get("detail") or {}).get("representatives") or [])]
        reps = [r for r in dict.fromkeys(reps) if r]
        if reps and st13.startswith(prefix):
            out[st13[len(prefix):]] = reps
    _TM_REPS[source] = (mtime, out)
    return out


def _is_pm(text: str) -> bool:
    """Protectmark: reprezentant PROTECTMARK sau Cătălin Neagu (fără diacritice, orice ordine)."""
    import re
    import unicodedata
    t = unicodedata.normalize("NFD", text or "").encode("ascii", "ignore").decode().upper()
    words = set(re.split(r"[^A-Z0-9]+", t))
    return bool(re.search(r"PROTECT\s*MARK", t)) or {"NEAGU", "CATALIN"} <= words


def _protectmark_by_day(db: Session) -> Dict:
    """(sursă, zi) → [câte mărci Protectmark are buletinul, câte dintre ele sunt deja monitorizate].
    Protectmark = reprezentant PROTECTMARK (OSIM) sau Cătălin Neagu (EUIPO); „_” acoperă diacriticele."""
    from sqlalchemy import and_, or_
    rep = BulletinMark.representative
    rows = set(db.query(BulletinMark.source, BulletinMark.bulletin_date, BulletinMark.application_number)
               .filter(or_(rep.ilike("%protect%mark%"), and_(rep.ilike("%neagu%"), rep.ilike("%c_t_lin%")))).all())
    # + mărcile fără reprezentant în buletin, dar cu Protectmark în fișa TMview
    for src in ("osim", "euipo"):
        apps = [a for a, names in _tmview_reps(src).items() if _is_pm(" ".join(names))]
        for i in range(0, len(apps), 500):
            rows |= set(db.query(BulletinMark.source, BulletinMark.bulletin_date, BulletinMark.application_number)
                        .filter(BulletinMark.source == src, BulletinMark.application_number.in_(apps[i:i + 500])).all())
    watched = _watched_numbers(db) if rows else set()
    out: Dict = {}
    for src, day, app in rows:
        v = out.setdefault((src, day), [0, 0])
        v[0] += 1
        v[1] += _num_key(app) in watched
    return out


@router.get("/runs")
def list_runs(db: Session = Depends(get_db)):
    """Rulările pe sursă, cele mai noi primele, plus totalurile pe ani."""
    out: Dict = {}
    pm = _protectmark_by_day(db)
    for source in ("osim", "euipo", "wipo"):
        runs = (db.query(MonitorRun).filter_by(source=source)
                .order_by(MonitorRun.bulletin_date.desc()).all())
        years: Dict = defaultdict(lambda: {"results": 0, "conflicts": 0, "days": 0})
        for r in runs:
            if r.status == "ok":
                y = years[r.bulletin_date[:4]]
                y["results"] += r.results or 0
                y["conflicts"] += r.conflicts or 0
                y["days"] += 1
        out[source] = {
            "runs": [{
                "date": r.bulletin_date, "status": r.status, "results": r.results or 0,
                "conflicts": r.conflicts or 0, "watch_count": r.watch_count or 0,
                "pm": pm.get((source, r.bulletin_date), [0, 0])[0],
                "pm_watched": pm.get((source, r.bulletin_date), [0, 0])[1],
                "trigger": r.trigger, "message": r.message or "",
                "finished_at": r.finished_at.isoformat() + "Z" if r.finished_at else None,
            } for r in runs],
            "years": [{"year": y, **v} for y, v in sorted(years.items(), reverse=True)],
        }
    return out


def _applicant_block(m: Dict) -> str:
    """731: numele + adresa, pe rânduri (ca în buletin)."""
    addr = (m.get("applicantAddress") or "").strip()
    names = [a.get("name", "") for a in (m.get("applicants") or []) if a.get("name")] \
        or list(m.get("applicantName") or [])
    # Adresa din buletin (OSIM 732 / EUIPO 731 din PDF) începe deja cu numele titularului.
    return addr or "; ".join(names)


def _representative_block(m: Dict) -> str:
    addr = (m.get("representativeAddress") or "").strip()
    if addr:
        return addr
    reps = [r.get("name") or r.get("fullName") or "" for r in (m.get("representatives") or [])]
    return "; ".join(r for r in reps if r) or (m.get("representative") or "")


def _mark_row(source: str, day: str, row: BulletinMark, tm_reps: Optional[List[str]] = None) -> Dict:
    m = row.data or {}
    if tm_reps and not (m.get("representatives") or m.get("representative") or m.get("representativeAddress")):
        # BOPI nu trece reprezentantul, dar fișa TMview îl are (ex. N NOIR COFFEE ROASTERS, 27.10.2026)
        m = dict(m, representatives=[{"name": n} for n in tm_reps])
    return {
        "application_number": row.application_number,
        "image":              m.get("markImageURI") or "",
        "application_date":   (row.application_date or "")[:10],
        "publication_date":   (row.publication_date or day)[:10],
        "name":               row.trademark_name or "",
        "applicant":          _applicant_block(m),
        "representative":     _representative_block(m),
        "applicant_names":    [a.get("name", "") for a in (m.get("applicants") or []) if a.get("name")]
                              or list(m.get("applicantName") or []),
        "representative_names": [r.get("name") or r.get("fullName") or "" for r in (m.get("representatives") or [])
                                 if r.get("name") or r.get("fullName")],
        "classes":            list(dict.fromkeys(int(c) if str(c).isdigit() else c for c in (row.nice_classes or []))),
        "link":               f"/mark.html?source={source}&date={day}&app={row.application_number}",
    }


@router.get("/results")
def day_results(source: str, date: str, db: Session = Depends(get_db)):
    _check_source(source)
    rows = (db.query(BulletinMark).filter_by(source=source, bulletin_date=date)
            .order_by(BulletinMark.application_number).all())
    run = db.query(MonitorRun).filter_by(source=source, bulletin_date=date).first()
    watched = _watched_numbers(db)
    reps = _tmview_reps(source)
    marks = [_mark_row(source, date, r, reps.get(r.application_number)) for r in rows]
    for m in marks:
        m["watched"] = _num_key(m["application_number"]) in watched
    return {"source": source, "date": date, "total": len(rows),
            "status": run.status if run else None, "marks": marks}


# ── Mărci din buletin → lista de monitorizare (ex. mărcile depuse prin Protectmark) ──────────

def _num_key(v) -> str:
    from routes.monitor import _num_key as k
    return k(v)


def _watched_numbers(db: Session) -> set:
    return {_num_key(a) for (a,) in db.query(WatchItem.application_number)
            .filter(WatchItem.application_number.isnot(None)) if a}


class AddToWatchIn(BaseModel):
    source:             str
    date:               str
    application_numbers: List[str]
    notification_email: str = ""
    frequency:          str = "weekly"
    offices:            List[str] = ["RO", "EM", "WO"]
    portfolio:          str = ""


def _bulletin_logo(source: str, mark: Dict, app: str) -> Optional[bytes]:
    """Logo-ul mărcii din buletin, pentru lista de monitorizare (comparația vizuală)."""
    from urllib.parse import parse_qs, urlparse
    from scrapers import bulletin_store
    try:
        saved = bulletin_store.get_image(source, app)
        if saved:
            return saved["data"]
        uri = mark.get("markImageURI") or ""
        if uri.startswith("http"):
            import requests
            r = requests.get(uri, timeout=20)
            return r.content if r.status_code == 200 and r.content else None
        if uri.startswith("/api/monitor/bulletin-image"):
            from routes.monitor import get_bulletin_image
            q = {k: v[0] for k, v in parse_qs(urlparse(uri).query).items()}
            resp = get_bulletin_image(q.get("source", source), q.get("app_num", app), q.get("slug"))
            if getattr(resp, "path", None):
                with open(resp.path, "rb") as f:
                    return f.read()
            return bytes(resp.body) or None
    except Exception as e:
        print(f"[DAILY] logo {source} {app}: {type(e).__name__}: {e}")
    return None


@router.post("/add-to-watch")
def add_to_watch(body: AddToWatchIn, db: Session = Depends(get_db)):
    """Adaugă la monitorizare mărcile bifate din tabelul „Results” al unui buletin. Mărcile deja
    monitorizate (același nr. de depozit) și cele figurative fără denumire sunt sărite."""
    import hashlib
    import uuid
    from routes.monitor import _parse_frequency, _parse_offices, DEFAULT_WATCH_OFFICES
    _check_source(body.source)
    email = body.notification_email.strip()      # opțional, ca la importul Excel
    if email and "@" not in email:
        raise HTTPException(400, "Emailul de notificare nu este valid.")
    wanted = {_num_key(a) for a in body.application_numbers if str(a).strip()}
    if not wanted:
        raise HTTPException(400, "Nu ați bifat nicio marcă.")
    rows = [r for r in db.query(BulletinMark).filter_by(source=body.source, bulletin_date=body.date)
            if _num_key(r.application_number) in wanted]
    watched = _watched_numbers(db)
    offices = _parse_offices(",".join(body.offices)) or list(DEFAULT_WATCH_OFFICES)
    frequency = _parse_frequency(body.frequency)
    office = {"osim": "OSIM", "euipo": "EUIPO", "wipo": "WIPO"}[body.source]
    d = body.date.split("-")
    portfolio = (body.portfolio.strip() or f"Buletin {office}")[:100] + (f" {d[2]}.{d[1]}.{d[0]}" if len(d) == 3 else "")

    added, duplicates, skipped = [], [], []
    for r in rows:
        m, key = r.data or {}, _num_key(r.application_number)
        label = {"app": r.application_number, "trademark": r.trademark_name or ""}
        if key in watched:
            duplicates.append(label)
            continue
        name = (r.trademark_name or "").strip()
        classes = [str(c) for c in (r.nice_classes or [])]
        if not name:
            skipped.append(dict(label, reason="marcă figurativă fără denumire"))
            continue
        if not classes:
            skipped.append(dict(label, reason="fără clase Nisa"))
            continue
        row = _mark_row(body.source, body.date, r, _tmview_reps(body.source).get(r.application_number))
        logo = _bulletin_logo(body.source, m, r.application_number)
        db.add(WatchItem(
            trademark_name=name, holder_name="; ".join(row["applicant_names"])[:300],
            nice_classes=classes, offices=offices, notification_email=email, frequency=frequency,
            reference_image_data=logo, reference_image=f"{uuid.uuid4().hex}.png" if logo else None,
            image_hash=hashlib.sha256(logo).hexdigest() if logo else None,
            application_number=r.application_number, filing_date=row["application_date"] or None,
            publication_date=row["publication_date"] or None,
            representative_name="; ".join(row["representative_names"])[:300] or None,
            origin_office=office, portfolio=portfolio, status="Publicată în buletin"))
        watched.add(key)
        added.append(label)
    db.commit()
    return {"added": len(added), "duplicates": len(duplicates), "skipped": len(skipped),
            "details": {"added": added, "duplicates": duplicates, "skipped": skipped}}


@router.get("/conflicts")
def day_conflicts(source: str, date: str, db: Session = Depends(get_db)):
    _check_source(source)
    conflicts = (db.query(MonitorConflict).filter_by(source=source, bulletin_date=date)
                 .order_by(MonitorConflict.like.desc(), MonitorConflict.application_number).all())
    marks = {r.application_number: r for r in
             db.query(BulletinMark).filter_by(source=source, bulletin_date=date)}
    out: List[Dict] = []
    for c in conflicts:
        bm = marks.get(c.application_number)
        mark = _mark_row(source, date, bm) if bm else {"application_number": c.application_number}
        out.append({**mark, "like": c.like, "identical": c.identical,
                    "watch_item_id": c.watch_item_id, "monitor": c.watch or {}})
    run = db.query(MonitorRun).filter_by(source=source, bulletin_date=date).first()
    return {"source": source, "date": date, "total": len(out),
            "status": run.status if run else None, "conflicts": out}
