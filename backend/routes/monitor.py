"""
Monitoring router — watch item CRUD, Excel import/template, manual run, history.
"""
import io
import os
import re
from datetime import datetime
from datetime import date as dt_date
from typing import List, Optional, Dict

from fastapi import APIRouter, Depends, Header, HTTPException, UploadFile, File, Form
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from db import get_db
from monitor_models import WatchItem, SeenTrademark, AlertLog, BulletinMark, BulletinImage
from monitor_service import run_watch_item
from paths import DATA_DIR

router = APIRouter(prefix="/api/monitor", tags=["monitor"])

# ── Pydantic schemas ──────────────────────────────────────────────────────────

class WatchItemCreate(BaseModel):
    trademark_name:     str
    holder_name:        str  = ""
    nice_classes:       List[str] = []
    offices:            List[str] = ["RO", "EM", "WO"]
    notification_email: str
    frequency:          str  = "weekly"   # daily / weekly / monthly
    application_number: str  = ""
    registration_number: str = ""
    filing_date:        str  = ""
    publication_date:   str  = ""
    representative_name: str = ""
    origin_office:      str  = ""


class WatchItemOut(BaseModel):
    id:                 int
    trademark_name:     str
    holder_name:        str
    nice_classes:       List[str]
    offices:            List[str]
    notification_email: str
    frequency:          str
    reference_image:    Optional[str] = None
    application_number: Optional[str] = None
    registration_number: Optional[str] = None
    filing_date:        Optional[str] = None
    publication_date:   Optional[str] = None
    representative_name: Optional[str] = None
    origin_office:      Optional[str] = None
    portfolio:          Optional[str] = None
    status:             Optional[str] = None
    mark_type:          Optional[str] = None
    expiry_date:        Optional[str] = None
    monitor_like:       Optional[float] = None
    active:             bool
    created_at:         datetime
    last_checked_at:    Optional[datetime]

    class Config:
        from_attributes = True


class AlertLogOut(BaseModel):
    id:            int
    sent_at:       datetime
    num_new_marks: int
    email_to:      str
    status:        str
    error_msg:     str

    class Config:
        from_attributes = True


# ── CRUD ──────────────────────────────────────────────────────────────────────

@router.get("/watches", response_model=List[WatchItemOut])
def list_watches(db: Session = Depends(get_db)):
    return db.query(WatchItem).order_by(WatchItem.created_at.desc()).all()


@router.post("/watch", response_model=WatchItemOut)
def create_watch(body: WatchItemCreate, db: Session = Depends(get_db)):
    if not body.trademark_name.strip():
        raise HTTPException(400, "Denumirea mărcii este obligatorie.")
    if not body.notification_email.strip():
        raise HTTPException(400, "Email-ul de notificare este obligatoriu.")
    item = WatchItem(**body.model_dump())
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@router.patch("/watch/{item_id}/toggle", response_model=WatchItemOut)
def toggle_watch(item_id: int, db: Session = Depends(get_db)):
    item = db.get(WatchItem, item_id)
    if not item:
        raise HTTPException(404, "Watch item negăsit.")
    item.active = not item.active
    db.commit()
    db.refresh(item)
    return item


class WatchLikeIn(BaseModel):
    monitor_like: Optional[float] = None


@router.patch("/watch/{item_id}/like", response_model=WatchItemOut)
def set_watch_like(item_id: int, body: WatchLikeIn, db: Session = Depends(get_db)):
    """Pragul de similaritate (0–1) al mărcii, folosit la monitorizarea zilnică. None = implicit 0.6."""
    item = db.query(WatchItem).filter(WatchItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Marca nu a fost găsită.")
    v = body.monitor_like
    if v is not None and not (0 < v <= 1):
        raise HTTPException(400, "Pragul trebuie să fie între 0 și 1 (ex. 0.6).")
    item.monitor_like = round(v, 2) if v is not None else None
    db.commit()
    db.refresh(item)
    return item


@router.delete("/watch/{item_id}")
def delete_watch(item_id: int, db: Session = Depends(get_db)):
    item = db.get(WatchItem, item_id)
    if not item:
        raise HTTPException(404, "Watch item negăsit.")
    db.query(SeenTrademark).filter(SeenTrademark.watch_item_id == item_id).delete()
    db.query(AlertLog).filter(AlertLog.watch_item_id == item_id).delete()
    db.delete(item)
    db.commit()
    return {"status": "deleted"}


@router.get("/history/{item_id}", response_model=List[AlertLogOut])
def get_history(item_id: int, db: Session = Depends(get_db)):
    item = db.get(WatchItem, item_id)
    if not item:
        raise HTTPException(404, "Watch item negăsit.")
    return (
        db.query(AlertLog)
        .filter(AlertLog.watch_item_id == item_id)
        .order_by(AlertLog.sent_at.desc())
        .limit(50)
        .all()
    )


# ── Mărci găsite (cumulativ, nu doar cele noi din ultima rulare) ──────────────

@router.get("/watch/{item_id}/found-marks")
def get_found_marks(item_id: int, db: Session = Depends(get_db)):
    """Toate mărcile detectate vreodată pentru acest watch item (SeenTrademark
    se acumulează permanent — o rulare nouă doar adaugă, nu șterge nimic)."""
    item = db.get(WatchItem, item_id)
    if not item:
        raise HTTPException(404, "Watch item negăsit.")
    rows = (
        db.query(SeenTrademark)
        .filter(SeenTrademark.watch_item_id == item_id)
        .order_by(SeenTrademark.first_seen_at.desc())
        .all()
    )
    return [
        {
            "st13": r.st13,
            "tm_name": r.tm_name,
            "tm_office": r.tm_office,
            "similarity_level": r.similarity_level,
            "application_date": r.application_date,
            "first_seen_at": r.first_seen_at,
        }
        for r in rows
    ]


# ── Manual run ────────────────────────────────────────────────────────────────

@router.post("/watch/{item_id}/run")
async def manual_run(item_id: int, db: Session = Depends(get_db)):
    item = db.get(WatchItem, item_id)
    if not item:
        raise HTTPException(404, "Watch item negăsit.")
    result = await run_watch_item(item, db)
    return result


# ── Rulare monitorizare pentru toată lista (ex: după descărcarea buletinelor) ──

_run_all_progress: dict = {
    "running": False, "done": 0, "total": 0,
    "results": [], "started_at": None, "finished_at": None,
}


@router.post("/run-all")
async def run_all_watches():
    """Pornește în fundal verificarea tuturor mărcilor active din listă,
    folosind sursele deja disponibile (TMview/EUIPO API + buletinele OSIM/EUIPO
    deja descărcate în cache — dacă au fost descărcate recent, nu se redescarcă)."""
    import asyncio
    from db import SessionLocal

    if _run_all_progress["running"]:
        return {"status": "already_running", **_run_all_progress}

    db = SessionLocal()
    try:
        items = db.query(WatchItem).filter(WatchItem.active == True).all()  # noqa: E712
        item_ids = [i.id for i in items]
    finally:
        db.close()

    if not item_ids:
        return {"status": "no_items", "message": "Nu există mărci active în listă."}

    _run_all_progress.update({
        "running": True, "done": 0, "total": len(item_ids), "results": [],
        "started_at": datetime.utcnow().isoformat(), "finished_at": None,
    })

    async def _bg_run_all(ids=item_ids):
        for wid in ids:
            bg_db = SessionLocal()
            try:
                item = bg_db.get(WatchItem, wid)
                if item and item.active:
                    try:
                        result = await run_watch_item(item, bg_db)
                        _run_all_progress["results"].append(result)
                    except Exception as e:
                        _run_all_progress["results"].append({
                            "watch_item_id": wid, "error": str(e),
                        })
            finally:
                bg_db.close()
                _run_all_progress["done"] += 1
        _run_all_progress["running"] = False
        _run_all_progress["finished_at"] = datetime.utcnow().isoformat()

    asyncio.ensure_future(_bg_run_all())
    return {"status": "started", "total": len(item_ids)}


@router.get("/run-all-status")
def run_all_status():
    return _run_all_progress


# ── Excel template ────────────────────────────────────────────────────────────

# Antetele sunt exact cele din tabelele de portofoliu ale cabinetului: foile OSIM (export OSIM)
# și EUIPO (export eSearch). Importul recunoaște ambele formate, în orice ordine a coloanelor.
TEMPLATE_OSIM_HEADERS = [
    "Nr Crt", "Denumire marcă", "Reprezentare marcă", "Clase Nisa", "Nr. marcă înregistrată", "ID Appli",
    "Nr. Depozit", "Dată de depozit", "Nr. registratură", "Dată înregistrare marcă", "Tip marcă",
    "Stare marcă", "Solicitant", "Titular", "Prag similaritate (opțional, implicit 0.6)", "Email notificare (opțional)",
]
TEMPLATE_EUIPO_HEADERS = [
    "Nr Crt", "Name", "Graphic representation", "Nice classes", "Filing number", "Basis", "Type",
    "Application reference", "Filing date/ Designation date", "Registration date", "Expiry date", "Status",
    "Publications", "Owner name", "Owner ID", "Owner country", "Representative name", "Representative ID",
    "Filing language", "Second language", "Kind of mark", "Acquired distinctiveness",
    "Prag similaritate (opțional, implicit 0.6)", "Email notificare (opțional)",
]


@router.get("/template")
def download_template():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    header_fill = PatternFill("solid", fgColor="1A3C5E")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    example_fill = PatternFill("solid", fgColor="EBF5FB")
    thin_border = Border(left=Side(style="thin"), right=Side(style="thin"),
                         top=Side(style="thin"), bottom=Side(style="thin"))

    def _sheet(ws, headers, example, widths):
        for col_idx, header in enumerate(headers, start=1):
            cell           = ws.cell(row=1, column=col_idx, value=header)
            cell.font      = header_font
            cell.fill      = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border    = thin_border
            ws.column_dimensions[cell.column_letter].width = widths.get(header, 16)
        ws.row_dimensions[1].height = 36
        ws.row_dimensions[2].height = 60   # loc pentru logo în coloana de reprezentare
        for col_idx, val in enumerate(example, start=1):
            cell           = ws.cell(row=2, column=col_idx, value=val)
            cell.fill      = example_fill
            cell.border    = thin_border
            cell.alignment = Alignment(vertical="center")
        ws.freeze_panes = "A2"

    wb = Workbook()
    ws = wb.active
    ws.title = "PORTOFOLIU OSIM"
    _sheet(ws, TEMPLATE_OSIM_HEADERS,
           ["Exemplu", "ACME", "", "5, 35", "123456", "X8288039", "M 2024 01234", "2024-03-12", "M2024/001234",
            "2024-09-18", "Verbală", "Înregistrată", "SC ACME SRL", "SC ACME SRL", 0.6, ""],
           {"Denumire marcă": 30, "Reprezentare marcă": 22, "Clase Nisa": 16, "Nr. Depozit": 18,
            "Solicitant": 30, "Titular": 34, "Email notificare (opțional)": 28})

    ws = wb.create_sheet("PORTOFOLIU EUIPO")
    _sheet(ws, TEMPLATE_EUIPO_HEADERS,
           ["Exemplu", "ACME", "", "5, 35, 42", "019012345", "EUTM", "Word", "", "12/3/2024", "18/9/2024",
            "12/3/2034", "Registered", "", "ACME SRL", "", "RO", "", "", "ro", "en", "Individual", "false", 0.6, ""],
           {"Name": 30, "Graphic representation": 22, "Nice classes": 16, "Filing number": 16,
            "Owner name": 30, "Representative name": 24, "Publications": 28, "Email notificare (opțional)": 28})

    ws = wb.create_sheet("Instrucțiuni")
    ws.column_dimensions["A"].width = 140
    notes = [
        "Cum se completează",
        "• Puteți avea oricâte foi (ex. una pe client și oficiu: „FITERMAN PHARMA OSIM”, „LOOK AHEAD EUIPO”) — se importă toate; numele foii devine portofoliul mărcii.",
        "• Fiecare foaie folosește antetul OSIM sau EUIPO de mai sus; coloanele pot fi în orice ordine. Obligatorii: denumirea mărcii și clasele Nisa.",
        "• Logo-ul: inserați imaginea în coloana „Reprezentare marcă” / „Graphic representation”, pe rândul mărcii — folosit pentru comparația vizuală.",
        "• Oficiul (OSIM / EUIPO) se deduce din foaie (Basis = EUTM, Nr. Depozit „M 2024 …”) sau din numele foii; e informativ.",
        "• Fiecare marcă, indiferent de oficiu, e verificată în buletinul OSIM, în buletinul EUIPO și în mărcile internaționale WIPO (Madrid) care desemnează RO sau UE.",
        "• Email notificare: opțional pe rând; dacă lipsește se folosește emailul completat în pagină la import.",
        "• Prag similaritate (0–1): o marcă nouă din buletin e conflict dacă scorul ≥ prag și are cel puțin o clasă comună; mărcile identice (scor 1) sunt conflict indiferent de clase. Gol = 0.6.",
        "• Rândurile „Exemplu” sunt ignorate. Mărcile identice (denumire + clase + imagine, cu același număr de depozit) nu se importă de două ori.",
    ]
    for i, t in enumerate(notes, start=1):
        c = ws.cell(row=i, column=1, value=t)
        c.font = Font(bold=True, size=12, color="1A3C5E") if i == 1 else Font(color="444444")
        c.alignment = Alignment(wrap_text=True, vertical="top")

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="template_monitorizare_marci.xlsx"'},
    )


# ── Excel import ──────────────────────────────────────────────────────────────

def _norm_header(h) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", str(h or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", t).strip()


# câmp -> cuvinte cheie (cod INID sau denumire), în ordinea de verificare; "=" = antet exact.
# Titularul/reprezentantul stau înaintea denumirii, ca „Owner name” să nu fie luat drept „Name”.
_HEADER_KEYS = [
    ("image",               ("imagine", "reprezentare marc", "graphic representation")),
    ("application_number",  ("(210)", "nr. depozit", "nr depozit", "filing number")),
    ("registration_number", ("(111)", "nr. inregistrare", "nr inregistrare", "nr. marca inregistrata",
                             "nr. marca intregistrata")),
    ("filing_date",         ("(220)", "data depunerii", "data de depozit", "filing date")),
    ("publication_date",    ("(442)", "data publicarii")),
    ("expiry_date",         ("expiry date", "data expirarii")),
    ("holder",              ("(731)", "titular", "owner name")),
    ("applicant",           ("solicitant",)),
    ("representative",      ("(740)", "reprezentant", "representative name")),
    ("name",                ("(541)", "(540)", "denumire", "=name")),
    ("classes",             ("(511)", "clase", "nice classes")),
    ("offices",             ("teritorii",)),
    ("origin_office",       ("oficiu", "=basis")),
    ("status",              ("stare marc", "=status")),
    ("mark_type",           ("tip marc", "=type")),
    ("email",               ("email",)),
    ("frequency",           ("frecven",)),
    ("monitor_like",        ("prag", "monitor_like", "=like")),
]

# ordinea veche a fișierului (înainte de reordonare) — pentru fișiere fără antet recunoscut
_LEGACY_COLUMNS = {"classes": 0, "name": 1, "image": 2, "holder": 3, "offices": 4, "email": 5,
                   "frequency": 6, "application_number": 7, "registration_number": 8, "filing_date": 9}

# Fiecare marcă din portofoliu e comparată cu buletinul OSIM, cu buletinul EUIPO și cu mărcile
# internaționale WIPO (Madrid) care desemnează RO / UE — indiferent de oficiul ei.
DEFAULT_WATCH_OFFICES = ["RO", "EM", "WO"]


def _header_field(h: str) -> Optional[str]:
    if not h:
        return None
    for field, keys in _HEADER_KEYS:
        if any(h == k[1:] if k.startswith("=") else k in h for k in keys):
            return field
    return None


def _map_columns(header_row, legacy: bool = True) -> dict:
    """Câmp -> index de coloană, după antet (cod INID sau denumire), deci fișierul poate avea
    coloanele în orice ordine. Dacă antetul nu conține câmpurile obligatorii, folosim ordinea
    veche (legacy=True) sau întoarcem {} (foaie care nu e un tabel de mărci)."""
    mapping: dict = {}
    for idx, cell in enumerate(header_row or []):
        field = _header_field(_norm_header(cell))
        if field and field not in mapping:
            mapping[field] = idx
    if not {"name", "classes"} <= set(mapping):
        return dict(_LEGACY_COLUMNS) if legacy else {}
    return mapping


def _detect_origin_office(raw, application_number: str, sheet_title: str) -> str:
    """OSIM / EUIPO / WIPO — din coloana Oficiu/Basis, altfel din numele foii, altfel din
    formatul numărului de depozit (OSIM: „M 2024 01234”, EUIPO: 9 cifre)."""
    for text in (raw, sheet_title):
        words = set(re.findall(r"[a-z]+", _norm_header(text)))
        if words & {"osim", "ro"}:
            return "OSIM"
        if words & {"euipo", "eutm", "em", "ue", "eu", "ohim"}:
            return "EUIPO"
        if words & {"wipo", "wo", "madrid", "ir"}:
            return "WIPO"
    num = (application_number or "").strip().upper()
    if re.match(r"^M\s*\d{4}", num):
        return "OSIM"
    if re.fullmatch(r"\d{8,9}", num):
        return "EUIPO"
    return ""


def _images_by_row(ws, image_col: Optional[int]) -> dict:
    """Imaginile din foaie, cheiate pe rândul (1-indexat) în care stau. O imagine care se
    întinde pe mai multe rânduri e atribuită rândului în care îi cade mijlocul; dacă pe un rând
    sunt mai multe, o preferăm pe cea din coloana de reprezentare."""
    found: dict = {}
    for img in getattr(ws, "_images", []):
        try:
            a = img.anchor._from
            row = a.row
            to = getattr(img.anchor, "to", None)
            if to is not None and to.row > a.row:
                last = to.row if to.rowOff > 0 else to.row - 1   # rândul final atins efectiv
                row = (a.row + max(last, a.row)) // 2
            data = img.ref.getvalue() if hasattr(img.ref, "getvalue") else None
            if not data:
                continue
            in_col = image_col is not None and a.col == image_col
            prev = found.get(row + 1)
            if prev is None or (in_col and not prev[1]):
                found[row + 1] = (data, in_col)
        except Exception:
            continue
    return {r: d for r, (d, _) in found.items()}


def _parse_classes(raw: str) -> List[str]:
    return [c.strip() for c in re.split(r"[,;\s]+", str(raw)) if c.strip().isdigit()]


def _parse_offices(raw: str) -> List[str]:
    return [o.strip().upper() for o in re.split(r"[,;\s]+", str(raw)) if o.strip()]


def _norm_watch_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().upper())


def _parse_filing_date(raw) -> str:
    """Normalizează o dată de depunere (celulă Excel — poate fi datetime, sau text
    în diverse formate) la "YYYY-MM-DD". Întoarce "" dacă lipsește sau nu poate fi
    recunoscută (o păstrăm ca text brut în acel caz, nu aruncăm eroare — e un câmp
    opțional, folosit doar pentru diferențiere, nu validat strict)."""
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (datetime, dt_date)):
        return raw.strftime("%Y-%m-%d")
    s = str(raw).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def _watch_identity_key(name: str, classes, image_hash: Optional[str]) -> tuple:
    """(511)+(540 verbal)+(540 imagine) — cele trei criterii de identitate cerute:
    aceeași denumire verbală, aceleași clase NICE, aceeași imagine (hash pe conținut,
    nu pe numele fișierului — două fișiere diferite cu exact același logo trebuie
    să dea același hash)."""
    return (_norm_watch_name(name), frozenset(str(c) for c in (classes or [])), image_hash)


def _is_duplicate_watch(existing: dict, candidate: dict) -> bool:
    """True doar dacă identitatea (nume+clase+imagine) coincide ȘI numerele de
    depozit/înregistrare (când sunt disponibile pe ambele) nu se contrazic — dacă
    ambele au un număr și acesta diferă, sunt mărci distincte, chiar dacă arată
    identic (ex. aceeași denumire refiled ulterior cu un nr. de depozit nou).
    Dacă niciuna dintre mărci nu are nici nr. de depozit, nici de înregistrare,
    folosim data depunerii ca ultimă diferențiere disponibilă."""
    if _watch_identity_key(existing["name"], existing["classes"], existing["image_hash"]) != \
       _watch_identity_key(candidate["name"], candidate["classes"], candidate["image_hash"]):
        return False

    e_app, c_app = (existing.get("application_number") or "").strip(), (candidate.get("application_number") or "").strip()
    if e_app and c_app and e_app != c_app:
        return False

    e_reg, c_reg = (existing.get("registration_number") or "").strip(), (candidate.get("registration_number") or "").strip()
    if e_reg and c_reg and e_reg != c_reg:
        return False

    if not e_app and not c_app and not e_reg and not c_reg:
        e_date, c_date = (existing.get("filing_date") or "").strip(), (candidate.get("filing_date") or "").strip()
        if e_date and c_date and e_date != c_date:
            return False

    return True


def _parse_like(raw) -> Optional[float]:
    """Pragul de conflict: 0.6 / 0,6 / 60 / 60% → 0.6. Gol sau invalid → None (implicit 0.6)."""
    if raw is None or str(raw).strip() == "":
        return None
    try:
        v = float(str(raw).strip().rstrip("%").replace(",", "."))
    except ValueError:
        return None
    if v > 1:
        v /= 100.0
    return round(v, 2) if 0 < v <= 1 else None


def _parse_frequency(raw: str) -> str:
    val = str(raw).strip().lower()
    return val if val in ("daily", "weekly", "monthly") else "weekly"


@router.get("/bulletin-status")
def bulletin_status():
    """Returnează lista tuturor buletinelor descărcate (OSIM + EUIPO)."""
    from scrapers.osim_bulletin  import list_processed as osim_list
    from scrapers.euipo_bulletin import list_processed as euipo_list
    return {
        "osim":  osim_list(),
        "euipo": euipo_list(),
    }


from scrapers.bulletin_enrich import apply_cached_detail, enrich_bulletin_marks, enrichment_stats
from scrapers import bulletin_store


def _bulletin_day(source: str, td) -> str:
    """Data (YYYY-MM-DD) sub care e salvat buletinul: ultima zi lucrătoare până la `td`
    (pentru gazeta WIPO, săptămânală: ultima joi)."""
    if source == "wipo":
        from scrapers.wipo_gazette import gazette_day
        return gazette_day(td).isoformat()
    if source == "osim":
        from scrapers.osim_bulletin import _prev_working_day
    else:
        from scrapers.euipo_bulletin import _prev_working_day
    return _prev_working_day(td).isoformat()


def _persist_bulletin(source: str, date: str) -> Optional[dict]:
    """Salvează în baza de date mărcile buletinului (cu detaliile deja aduse) și imaginile lor.
    Nu aruncă erori — salvarea e un plus, nu trebuie să strice descărcarea sau afișarea."""
    from datetime import date as date_type
    try:
        td  = date_type.fromisoformat(date)
        day = _bulletin_day(source, td)
        marks = _load_bulletin_marks(source, date, prefer_db=False)
        res = bulletin_store.save_bulletin_marks(source, day, marks)
        if source == "osim":
            from scrapers.osim_bulletin import get_bulletin_image_path, _date_slug
            slug = _date_slug(date_type.fromisoformat(day))
            for m in marks:
                app = str(m.get("applicationNumber") or "")
                path = get_bulletin_image_path(slug, app) if app and m.get("markImageURI") else None
                if path and not bulletin_store.has_image("osim", app):
                    with open(path, "rb") as f:
                        bulletin_store.save_image("osim", app, f.read(), "image/png")
        print(f"[BULLETIN-DB] {source} {day}: {res}")
        return res
    except Exception as e:
        print(f"[BULLETIN-DB] Salvare eșuată ({source} {date}): {type(e).__name__}: {e}")
        return None


def _load_bulletin_marks(source: str, date: str, prefer_db: bool = True) -> List[Dict]:
    """Încarcă mărcile dintr-un buletin deja descărcat (OSIM sau EUIPO), fără
    să pornească vreo descărcare — folosit atât de /bulletin-marks cât și de
    /bulletin-compare. Întâi din baza de date (rămâne după ce cache-ul de fișiere se pierde),
    apoi din fișierele descărcate."""
    from datetime import date as date_type

    try:
        td = date_type.fromisoformat(date)
    except ValueError:
        raise HTTPException(400, f"Dată invalidă: {date}")

    if source == "wipo":
        # Gazeta WIPO e salvată doar în DB (la rularea monitorizării), cu detaliile din TMview.
        return bulletin_store.load_bulletin_marks("wipo", _bulletin_day("wipo", td))

    if prefer_db and source in ("osim", "euipo"):
        try:
            day = _bulletin_day(source, td)
            saved = bulletin_store.load_bulletin_marks(source, day)
        except Exception as e:
            print(f"[BULLETIN-DB] Citire eșuată ({source} {date}): {e}")
            saved = []
        if saved:
            return apply_cached_detail(source, saved, bulletin_date=day if source == "osim" else None)

    if source == "osim":
        from scrapers.osim_bulletin import _prev_working_day, _date_slug, parse_pdf_cached, CACHE_DIR
        import os
        working = _prev_working_day(td)
        slug    = _date_slug(working)
        pdf     = os.path.join(CACHE_DIR, f"{slug}.pdf")
        if not os.path.exists(pdf):
            raise HTTPException(404, "Buletinul OSIM pentru această dată nu a fost descărcat încă.")
        return apply_cached_detail("osim", parse_pdf_cached(pdf, slug), bulletin_date=working.isoformat())

    elif source == "euipo":
        from scrapers.euipo_bulletin import is_bulletin_cached, should_run_sync, fetch_euipo_for_date
        # Nu descărcăm niciodată aici — un PDF nedescărcat poate lua minute și
        # bloca acest request. Cere apelantului să pornească /bulletin-fetch
        # întâi (are logica async + cooldown); aici doar citim ce e deja gata.
        if not should_run_sync(td):
            raise HTTPException(425, "Buletinul EUIPO încă nu e disponibil pentru această dată — "
                                      "porniți întâi POST /api/monitor/bulletin-fetch și așteptați finalizarea.")
        skip_pdf = not is_bulletin_cached(td)
        marks, info = fetch_euipo_for_date(td, skip_pdf)
        if not marks and info.get("status") not in ("ok_api", "ok_bulletin"):
            raise HTTPException(404, info.get("error") or "Buletinul EUIPO pentru această dată nu a fost descărcat încă.")
        return apply_cached_detail("euipo", marks)

    else:
        raise HTTPException(400, "source trebuie să fie 'osim' sau 'euipo'")


@router.get("/bulletin-marks")
def get_bulletin_marks(source: str, date: str):
    """
    Returnează mărcile dintr-un buletin descărcat anterior.
    source: 'osim' | 'euipo'
    date: 'YYYY-MM-DD'
    """
    marks = _load_bulletin_marks(source, date)
    return {"source": source, "date": date, "total": len(marks), "marks": marks,
            "enriched": sum(1 for m in marks if m.get("_detail_enriched"))}


@router.get("/bulletin-mark")
async def get_bulletin_mark(source: str, date: str, app_num: str):
    """O singură marcă din buletin, cu toate datele — pentru pagina ei proprie. Dacă
    detaliile din TMview nu au fost aduse încă, le aduce acum (doar pentru această marcă)."""
    import asyncio

    def _find():
        return next((m for m in _load_bulletin_marks(source, date)
                     if str(m.get("applicationNumber", "")) == app_num), None)

    mark = _find()
    if not mark:
        raise HTTPException(404, f"Marca {app_num} nu există în acest buletin.")
    if not mark.get("_detail_enriched") and source != "wipo":
        try:
            await asyncio.wait_for(enrich_bulletin_marks(source, [mark]), timeout=25)
        except Exception:
            pass
        mark = _find() or mark
    # apply_cached_detail scoate adresa reprezentantului (tabelele vechi arătau doar numele);
    # pagina mărcii o arată, ca în fișa din buletin — o luăm din marca salvată.
    rep_addr = mark.get("representativeAddress")
    if not rep_addr:
        try:
            from datetime import date as date_type
            day = _bulletin_day(source, date_type.fromisoformat(date))
            raw = next((x for x in bulletin_store.load_bulletin_marks(source, day)
                        if str(x.get("applicationNumber", "")) == app_num), {})
            rep_addr = raw.get("representativeAddress")
        except Exception:
            rep_addr = None
    return {**mark, "representativeAddress": rep_addr, "_links": _mark_links(source, date, mark)}


def _mark_links(source: str, date: str, mark: Dict) -> Dict:
    """Dosarul oficial (EUIPO eSearch / PDF-ul BOPI) și fișa TMview a unei mărci din buletin."""
    from scrapers.bulletin_enrich import tmview_st13
    app = str(mark.get("applicationNumber") or "").replace(" ", "")
    st13 = tmview_st13(source, mark)
    links = {"tmview": f"https://www.tmdn.org/tmview/#/tmview/detail/{st13}" if st13 else ""}
    if source == "wipo":
        from scrapers.wipo_gazette import MONITOR_URL, st13 as wipo_st13
        links["tmview"] = f"https://www.tmdn.org/tmview/#/tmview/detail/{wipo_st13(app)}"
        links["official"] = MONITOR_URL.format(irn=app)
        links["official_label"] = "WIPO Madrid Monitor"
    elif source == "euipo":
        links["official"] = f"https://euipo.europa.eu/eSearch/#details/trademarks/{app}"
        links["official_label"] = "EUIPO"
    else:
        try:
            from datetime import date as date_type
            from scrapers.osim_bulletin import _bopi_url
            links["official"] = _bopi_url(date_type.fromisoformat(_bulletin_day("osim", date_type.fromisoformat(date))))
            links["official_label"] = "BOPI (PDF)"
        except Exception:
            pass
    return links


@router.get("/saved-bulletins")
def saved_bulletins():
    """Buletinele salvate în baza de date (cu numărul de mărci și câte au detalii complete)
    + tipul bazei de date și dacă supraviețuiește unui deploy."""
    from db import db_info
    return {"bulletins": bulletin_store.list_saved_bulletins(), "db": db_info(),
            "prefetch_enabled": bulletin_prefetch_enabled()}


# ── Descărcarea automată a buletinelor (pornită/oprită din pagină) ────────────
# Starea e în app_state (DB), ca să rămână oprită și după deploy/repornire.
_PREFETCH_KEY = "bulletin_prefetch"


def bulletin_prefetch_enabled() -> bool:
    from db import SessionLocal
    from monitor_models import AppState
    db = SessionLocal()
    try:
        row = db.get(AppState, _PREFETCH_KEY)
        return bool((row.value or {}).get("enabled", True)) if row else True
    finally:
        db.close()


def _set_bulletin_prefetch(enabled: bool) -> None:
    from db import SessionLocal
    from monitor_models import AppState
    db = SessionLocal()
    try:
        row = db.get(AppState, _PREFETCH_KEY)
        if row is None:
            row = AppState(key=_PREFETCH_KEY)
            db.add(row)
        row.value = {"enabled": enabled}
        row.updated_at = datetime.utcnow()
        db.commit()
    finally:
        db.close()


class PrefetchToggle(BaseModel):
    enabled: bool


@router.post("/bulletin-prefetch")
def set_bulletin_prefetch(body: PrefetchToggle):
    _set_bulletin_prefetch(body.enabled)
    return {"prefetch_enabled": body.enabled}


@router.post("/saved-bulletins/delete-all")
def delete_all_saved_bulletins(db: Session = Depends(get_db)):
    """Șterge toate buletinele salvate: mărcile și imaginile din DB + fișierele descărcate
    (PDF-uri, cache-ul parsat, lista „procesate”) de pe discul containerului, ca o descărcare
    ulterioară să le ia de la zero. Oprește și descărcarea automată, altfel s-ar umple iar."""
    import shutil
    from scrapers import osim_bulletin, euipo_bulletin
    from monitor_models import MonitorRun
    _set_bulletin_prefetch(False)
    # Buletinele zilelor monitorizate rămân: pe ele se sprijină tabelele Results / Conflicts
    # din Monitorizare, care trebuie să poată fi consultate oricând ulterior.
    kept_days = {(r.source, r.bulletin_date) for r in db.query(MonitorRun.source, MonitorRun.bulletin_date)}
    marks = images = 0
    days = db.query(BulletinMark.source, BulletinMark.bulletin_date).distinct().all()
    for src, day in days:
        if (src, day) not in kept_days:
            marks += db.query(BulletinMark).filter_by(source=src, bulletin_date=day).delete(synchronize_session=False)
    for src in {d[0] for d in days} | {r[0] for r in db.query(BulletinImage.source).distinct()}:
        keep = [a for (a,) in db.query(BulletinMark.application_number).filter_by(source=src).distinct()]
        q = db.query(BulletinImage).filter(BulletinImage.source == src)
        if keep:
            q = q.filter(~BulletinImage.application_number.in_(keep))
        images += q.delete(synchronize_session=False)
    db.commit()
    # PostgreSQL nu micșorează fișierele tabelelor la DELETE — doar VACUUM FULL dă spațiul înapoi
    # (Railway taxează volumul după spațiul ocupat). Rulează în afara unei tranzacții.
    from db import engine
    if engine.dialect.name == "postgresql":
        from sqlalchemy import text
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
            c.execute(text("VACUUM FULL bulletin_marks"))
            c.execute(text("VACUUM FULL bulletin_images"))
    for d in (osim_bulletin.CACHE_DIR, euipo_bulletin.CACHE_DIR):
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d, exist_ok=True)
    return {"deleted_marks": marks, "deleted_images": images, "prefetch_enabled": False}


@router.get("/saved-marks")
def saved_marks(q: str = "", source: str = "", date: str = "", nice_class: str = "",
                limit: int = 100, offset: int = 0):
    """Caută în TOATE mărcile salvate (din toate buletinele): după denumire, solicitant,
    reprezentant sau număr de cerere; opțional filtrat pe sursă, dată sau clasă NICE."""
    return bulletin_store.search_saved_marks(q, source, date, nice_class, min(max(limit, 1), 500), max(offset, 0))


# ── Backup / restaurare bază de date ───────────────────────────────────────────
# Baza de date conține lista de monitorizare (cu emailuri) — de aceea export/import cer un token
# secret, setat de tine în Railway ca variabilă de mediu BACKUP_TOKEN. Fără token setat,
# ambele endpoint-uri sunt dezactivate.

def _require_backup_token(token: Optional[str]) -> None:
    import hmac
    expected = os.environ.get("BACKUP_TOKEN", "")
    if not expected:
        raise HTTPException(503, "Backup dezactivat: setează variabila de mediu BACKUP_TOKEN în Railway "
                                 "(o parolă la alegere), apoi reîncearcă.")
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(403, "Token de backup greșit.")


_RESTORE_README = """Backup baza de date - Trademark Checker

Conținut:
  monitor.db        - baza de date SQLite (lista de monitorizare, mărcile din buletine, imaginile lor)
  watch_images/     - logo-urile de referință ale mărcilor monitorizate (import Excel)
  manifest.json     - data backup-ului și numărul de înregistrări

Restaurare pe calculatorul tău (din folderul proiectului):
  python3 tools/restore_backup.py calea/catre/acest-backup.zip
apoi pornești aplicația local:  ./start.sh   (http://localhost:8000)
"""


def _copy_all_tables(src_engine, dst_engine, replace: bool = False) -> dict:
    """Copiază toate tabelele aplicației între două baze de date (SQLite sau PostgreSQL). Pentru
    PostgreSQL ca destinație, resetează și secvențele id-urilor după inserare."""
    from sqlalchemy import text
    from db import Base
    Base.metadata.create_all(dst_engine)
    tables = Base.metadata.sorted_tables
    counts = {}
    with src_engine.connect() as s_conn, dst_engine.begin() as d_conn:
        if replace:
            for t in reversed(tables):
                d_conn.execute(t.delete())
        for t in tables:
            rows = [dict(r) for r in s_conn.execute(t.select()).mappings().all()]
            for i in range(0, len(rows), 500):
                d_conn.execute(t.insert(), rows[i:i + 500])
            counts[t.name] = len(rows)
            if dst_engine.dialect.name == "postgresql" and "id" in t.c and rows:
                d_conn.execute(text(
                    f"SELECT setval(pg_get_serial_sequence('{t.name}', 'id'), (SELECT MAX(id) FROM {t.name}))"))
    return counts


@router.get("/db-export")
def db_export(x_backup_token: Optional[str] = Header(None)):
    """Descarcă un backup complet (zip): baza de date + logo-urile de referință."""
    import json, shutil, sqlite3, tempfile, zipfile
    from datetime import datetime as _dt
    from fastapi.responses import FileResponse
    from starlette.background import BackgroundTask
    from db import db_info, SessionLocal
    _require_backup_token(x_backup_token)
    info = db_info()

    tmp  = tempfile.mkdtemp(prefix="backup_")
    snap = os.path.join(tmp, "monitor.db")
    if info["engine"] == "sqlite":
        src, dst = sqlite3.connect(info["path"]), sqlite3.connect(snap)
        try:
            src.backup(dst)                  # copie consistentă, chiar dacă aplicația scrie în același timp
        finally:
            dst.close(); src.close()
    else:
        # PostgreSQL → fișier SQLite, ca backup-ul să se poată deschide direct pe calculator
        from sqlalchemy import create_engine
        from db import engine as _pg_engine
        lite = create_engine(f"sqlite:///{snap}")
        try:
            _copy_all_tables(_pg_engine, lite)
        finally:
            lite.dispose()

    db = SessionLocal()
    try:
        manifest = {
            "created_at": _dt.utcnow().isoformat() + "Z",
            "watch_items":    db.query(WatchItem).count(),
            "bulletin_marks": db.query(BulletinMark).count(),
            "bulletin_images": db.query(BulletinImage).count(),
        }
    finally:
        db.close()

    stamp = _dt.utcnow().strftime("%Y-%m-%d_%H%M")
    zpath = os.path.join(tmp, f"backup-marci-{stamp}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(snap, "monitor.db")
        if os.path.isdir(WATCH_IMAGE_DIR):
            for fn in os.listdir(WATCH_IMAGE_DIR):
                z.write(os.path.join(WATCH_IMAGE_DIR, fn), f"watch_images/{fn}")
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
        z.writestr("LEGGIMI.txt", _RESTORE_README)
    return FileResponse(zpath, media_type="application/zip", filename=os.path.basename(zpath),
                        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True))


@router.post("/db-import")
async def db_import(file: UploadFile = File(...), x_backup_token: Optional[str] = Header(None)):
    """Restaurează dintr-un backup (zip creat de /db-export): ÎNLOCUIEȘTE conținutul bazei de date."""
    import shutil, sqlite3, tempfile, zipfile
    from db import db_info, engine, _ensure_columns, _ensure_columns_for
    _require_backup_token(x_backup_token)
    info = db_info()

    tmp = tempfile.mkdtemp(prefix="restore_")
    try:
        zp = os.path.join(tmp, "up.zip")
        with open(zp, "wb") as f:
            shutil.copyfileobj(file.file, f)
        try:
            with zipfile.ZipFile(zp) as z:
                if "monitor.db" not in z.namelist():
                    raise HTTPException(400, "Arhiva nu conține monitor.db — nu e un backup valid.")
                z.extract("monitor.db", tmp)
                images = [n for n in z.namelist() if n.startswith("watch_images/") and not n.endswith("/")]
                os.makedirs(WATCH_IMAGE_DIR, exist_ok=True)
                for n in images:
                    with z.open(n) as srcf, open(os.path.join(WATCH_IMAGE_DIR, os.path.basename(n)), "wb") as out:
                        shutil.copyfileobj(srcf, out)
        except zipfile.BadZipFile:
            raise HTTPException(400, "Fișierul nu e o arhivă zip validă.")

        src = sqlite3.connect(os.path.join(tmp, "monitor.db"))
        try:
            if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise HTTPException(400, "Baza de date din backup e coruptă.")
            tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "watch_items" not in tables:
                raise HTTPException(400, "Backup-ul nu conține tabelele aplicației.")
            if info["engine"] == "sqlite":
                dst = sqlite3.connect(info["path"])
                try:
                    src.backup(dst)
                finally:
                    dst.close()
        finally:
            src.close()
        counts = None
        if info["engine"] != "sqlite":
            # backup (SQLite) → PostgreSQL: înlocuiește conținutul tabelelor
            from sqlalchemy import create_engine
            lite = create_engine(f"sqlite:///{os.path.join(tmp, 'monitor.db')}")
            try:
                _ensure_columns_for(lite)
                counts = _copy_all_tables(lite, engine, replace=True)
            finally:
                lite.dispose()
        engine.dispose()
        _ensure_columns()                     # backup mai vechi: adaugă coloanele apărute între timp
        return {"status": "restored", "images": len(images), "rows": counts}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_enrich_jobs: dict = {}   # "source:date" -> {"running": bool, "progress": dict, "result": dict|None, "error": str|None}


async def run_bulletin_enrich(source: str, date: str) -> Dict:
    """Aduce detaliile complete ale mărcilor din buletin (produse/servicii, date,
    solicitanți/reprezentanți etc.) și le salvează în baza de date."""
    import asyncio
    key = f"{source}:{date}"
    job = _enrich_jobs.get(key)
    if job and job.get("running"):
        return {"status": "already_running", "progress": job["progress"]}
    marks = _load_bulletin_marks(source, date)
    progress: dict = {}
    _enrich_jobs[key] = {"running": True, "progress": progress, "result": None, "error": None}
    try:
        result = await enrich_bulletin_marks(source, marks, progress)
        await asyncio.get_event_loop().run_in_executor(None, _persist_bulletin, source, date)
        _enrich_jobs[key] = {"running": False, "progress": progress, "result": result, "error": None}
        return {"status": "done", **result}
    except Exception as e:
        _enrich_jobs[key] = {"running": False, "progress": progress, "result": None, "error": str(e)}
        return {"status": "error", "error": str(e)}


@router.post("/bulletin-enrich/start")
async def start_bulletin_enrich(source: str, date: str):
    import asyncio
    key = f"{source}:{date}"
    job = _enrich_jobs.get(key)
    if job and job.get("running"):
        return {"status": "already_running", "progress": job["progress"]}
    _load_bulletin_marks(source, date)   # 404/425 imediat dacă buletinul nu e gata
    asyncio.ensure_future(run_bulletin_enrich(source, date))
    return {"status": "started"}


@router.get("/bulletin-enrich/status")
def bulletin_enrich_status(source: str, date: str):
    job = _enrich_jobs.get(f"{source}:{date}")
    if not job:
        return {"status": "not_started", **enrichment_stats(source, _load_bulletin_marks(source, date))}
    if job.get("running"):
        return {"status": "running", "progress": job["progress"]}
    if job.get("error"):
        return {"status": "error", "error": job["error"]}
    return {"status": "done", **job["result"]}


def _compute_bulletin_compare(source: str, date: str) -> Dict:
    """
    Compară fiecare marcă din buletinul descărcat (OSIM/EUIPO) cu toată lista
    de mărci monitorizate, folosind exact algoritmul de similaritate din
    monitorizare (SimilarityAgent), și întoarce perechile potrivite
    (marcă din buletin ↔ marcă monitorizată), sortate după nivel de risc și
    procent de asemănare. CPU-bound (rapidfuzz) — poate lua zeci de secunde
    pentru buletine mari (EUIPO are ~1500 mărci/zi față de ~40 la OSIM), de
    aceea rulează ca job de fundal, nu direct în request.

    Filtrare: o pereche apare doar dacă are AND (nu OR) — clase NICE comune
    ȘI similaritate de nume ≥ prag mediu (risc medium/high/very_high). Doar
    numele asemănător sau doar clasa comună, fără celălalt criteriu, produce
    prea multe potriviri irelevante (ex. nume complet diferite dar cu scor
    ridicat din cauza unui cuvânt comun scurt, sau mărci din domenii total
    diferite care întâmplător au aceeași clasă NICE).
    """
    from monitor_service import _similarity
    from db import SessionLocal

    marks = _load_bulletin_marks(source, date)
    # Analizatorul de similaritate renormalizează câmpurile (ex. solicitanții), deci pentru
    # afișarea completă în tabel trimitem marca originală din buletin, îmbogățită.
    marks_by_app = {str(m.get("applicationNumber", "")): m for m in marks}

    db = SessionLocal()
    try:
        relevant_codes = ("RO", "EU") if source == "osim" else ("EM", "EU")
        items = db.query(WatchItem).filter(WatchItem.active == True).all()  # noqa: E712
        items = [it for it in items if any((o or "").upper() in relevant_codes for o in (it.offices or []))]

        rows = []
        for item in items:
            classes = item.nice_classes or []
            watch_classes = {str(c) for c in classes}
            analysis = _similarity.analyze(item.trademark_name, marks, classes, user_offices=item.offices)
            for entry in analysis["conflicts"] + analysis["similar"]:
                reps = entry.get("representatives") or []
                rep_str = ", ".join(r.get("name", "") for r in reps if r.get("name")) or entry.get("representative", "") or ""
                bulletin_classes = entry.get("niceClass") or []
                class_overlap = bool(watch_classes & set(bulletin_classes))
                if not class_overlap or entry["risk_level"] == "low":
                    continue
                rows.append({
                    "bulletin_app_number": entry.get("applicationNumber", ""),
                    "bulletin_name":       entry.get("tmName", ""),
                    "bulletin_holder":     ", ".join(entry.get("applicantName") or []),
                    "bulletin_representative": rep_str,
                    "bulletin_classes":    bulletin_classes,
                    "bulletin_image":      entry.get("markImageURI"),
                    "bulletin_mark":       marks_by_app.get(str(entry.get("applicationNumber", ""))) or entry,
                    "watch_item_id":       item.id,
                    "watch_item_name":     item.trademark_name,
                    "watch_item_classes":  classes,
                    "watch_item_holder":   item.holder_name or "",
                    "similarity_percent":  round(entry["similarity"]["combined_score"]),
                    "risk_level":          entry["risk_level"],
                    "class_overlap":       class_overlap,
                })
    finally:
        db.close()

    _risk_ord = {"very_high": 0, "high": 1, "medium": 2, "low": 3}
    rows.sort(key=lambda r: (
        _risk_ord.get(r["risk_level"], 4),
        0 if r["class_overlap"] else 1,
        -r["similarity_percent"],
    ))

    return {
        "source": source, "date": date,
        "total_bulletin_marks": len(marks),
        "total_matches": len(rows),
        "rows": rows,
    }


_compare_jobs: dict = {}   # "source:date" -> {"running": bool, "result": dict|None, "error": str|None}


@router.post("/bulletin-compare/start")
async def start_bulletin_compare(source: str, date: str):
    import asyncio

    key = f"{source}:{date}"
    job = _compare_jobs.get(key)
    if job and job.get("running"):
        return {"status": "already_running"}
    if job and job.get("result") is not None:
        return {"status": "done", **job["result"]}

    _compare_jobs[key] = {"running": True, "result": None, "error": None}

    loop = asyncio.get_event_loop()

    async def _bg():
        try:
            result = await loop.run_in_executor(None, _compute_bulletin_compare, source, date)
            _compare_jobs[key] = {"running": False, "result": result, "error": None}
        except HTTPException as e:
            _compare_jobs[key] = {"running": False, "result": None, "error": e.detail}
        except Exception as e:
            _compare_jobs[key] = {"running": False, "result": None, "error": str(e)}

    asyncio.ensure_future(_bg())
    return {"status": "started"}


@router.get("/bulletin-compare/status")
def bulletin_compare_status(source: str, date: str):
    key = f"{source}:{date}"
    job = _compare_jobs.get(key)
    if not job:
        return {"status": "not_started"}
    if job.get("running"):
        return {"status": "running"}
    if job.get("error"):
        return {"status": "error", "error": job["error"]}
    return {"status": "done", **job["result"]}


@router.get("/watch-image/{filename}")
def get_watch_image(filename: str, db: Session = Depends(get_db)):
    """Servește logo-ul de referință al unui watch item, inserat la import Excel — de pe disc,
    altfel din DB (fișierul se pierde la redeploy dacă nu e montat un Volume)."""
    from fastapi.responses import FileResponse, Response
    safe = re.sub(r'[^a-fA-F0-9]', '', filename.rsplit(".", 1)[0]) + ".png"
    path = os.path.join(WATCH_IMAGE_DIR, safe)
    if os.path.exists(path):
        return FileResponse(path, media_type="image/png")
    item = db.query(WatchItem).filter(WatchItem.reference_image == safe).first()
    if not item or not item.reference_image_data:
        raise HTTPException(404, "Imaginea nu a fost găsită.")
    data = bytes(item.reference_image_data)
    try:
        os.makedirs(WATCH_IMAGE_DIR, exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
    except OSError:
        pass
    mt = "image/jpeg" if data[:3] == b"\xff\xd8\xff" else "image/png"
    return Response(data, media_type=mt, headers={"Cache-Control": "public, max-age=86400"})


@router.get("/bulletin-image")
def get_bulletin_image(source: str, app_num: str, slug: Optional[str] = None):
    """Servește imaginea unei mărci figurative.
    - osim: extrasă local din PDF-ul buletinului la parsare (necesită slug).
    - euipo: preluată live prin API-ul EUIPO autentificat (Bearer + X-IBM-Client-Id) —
      NU prin URL-ul public TMview, care nu are încă imaginea pentru mărci proaspăt
      depuse (întoarce un placeholder identic pentru toate, 1458 bytes)."""
    from fastapi.responses import FileResponse, Response

    if source == "osim":
        if not slug:
            raise HTTPException(400, "Parametrul 'slug' e obligatoriu pentru sursa 'osim'.")
        from scrapers.osim_bulletin import get_bulletin_image_path
        path = get_bulletin_image_path(slug, app_num)
        if not path:
            saved = bulletin_store.get_image("osim", app_num)      # fișierul a dispărut → din baza de date
            if saved:
                return Response(content=saved["data"], media_type=saved["content_type"])
            raise HTTPException(404, "Imaginea nu a fost găsită (posibil marcă doar textuală, sau buletinul nu a fost încă parsat).")
        return FileResponse(path, media_type="image/png")

    if source == "euipo":
        import requests
        from agents.euipo_agent import EUIPO_SEARCH_URL, EUIPO_CLIENT_ID, euipo_available, _get_access_token
        saved = bulletin_store.get_image("euipo", app_num)
        if saved:
            return Response(content=saved["data"], media_type=saved["content_type"])
        if not euipo_available():
            raise HTTPException(503, "EUIPO API neconfigurat.")
        try:
            token = _get_access_token()
            r = requests.get(
                f"{EUIPO_SEARCH_URL}/{app_num}/image/thumbnail",
                headers={"Authorization": f"Bearer {token}", "X-IBM-Client-Id": EUIPO_CLIENT_ID},
                timeout=15,
            )
        except Exception as e:
            raise HTTPException(502, f"Eroare la preluarea imaginii EUIPO: {e}")
        if r.status_code != 200:
            raise HTTPException(404 if r.status_code == 404 else 502,
                                 f"EUIPO nu a returnat imaginea (status {r.status_code}).")
        ctype = r.headers.get("content-type", "image/jpeg")
        try:
            bulletin_store.save_image("euipo", app_num, r.content, ctype)   # păstrăm imaginea în baza de date
        except Exception as e:
            print(f"[BULLETIN-DB] Imagine EUIPO nesalvată ({app_num}): {e}")
        return Response(content=r.content, media_type=ctype)

    raise HTTPException(400, "source trebuie să fie 'osim' sau 'euipo'")


@router.post("/bulletin-upload")
async def upload_bulletin_pdf(bulletin_id: str, file: UploadFile = File(...)):
    """
    Încarcă manual un PDF de buletin EUIPO deja descărcat (ex. prin browser, când
    descărcarea directă de pe server eșuează din cauza instabilității conexiunii pe
    fișiere mari). bulletin_id: formatul "YYYY/NNN" (ex. "2026/158").
    Salvează în cache-ul local, exact unde l-ar fi pus fetch_euipo_for_date() —
    următoarea cerere pentru acea dată îl folosește direct, fără să mai descarce.
    """
    import os
    from scrapers.euipo_bulletin import CACHE_DIR, _fetch_bulletin_list, _date_slug

    m = re.match(r'^(\d{4})/(\d+)$', bulletin_id.strip())
    if not m:
        raise HTTPException(400, 'bulletin_id trebuie în formatul "YYYY/NNN", ex. "2026/158"')
    year = int(m.group(1))

    bulletins = _fetch_bulletin_list(year)
    match = next((b for b in bulletins if b["id"] == bulletin_id), None)
    if not match:
        raise HTTPException(404, f"Buletinul {bulletin_id} nu a fost găsit în lista oficială EUIPO pentru {year}.")

    content = await file.read()
    if not content or content[:5] != b"%PDF-" or b"%%EOF" not in content[-2048:]:
        raise HTTPException(400, "Fișierul nu pare un PDF complet și valid (lipsește marcajul %%EOF).")

    slug  = _date_slug(match["date"])
    local = os.path.join(CACHE_DIR, f"{slug}.pdf")
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(local, "wb") as f:
        f.write(content)

    return {"status": "saved", "bulletin_id": bulletin_id, "bulletin_date": match["date"].isoformat(),
            "slug": slug, "size_kb": len(content) // 1024}


@router.post("/bulletin-fetch")
async def trigger_bulletin_fetch(
    source: str = "both",          # "osim" | "euipo" | "both"
    target_date: Optional[str] = None,   # ISO date string "YYYY-MM-DD"
):
    """
    Descarcă buletinul pentru o dată specificată (sau cel mai recent dacă lipsește).
    source: "osim" | "euipo" | "both"
    target_date: "YYYY-MM-DD" (opțional, implicit azi)
    """
    import asyncio
    from datetime import date as date_type
    from scrapers.osim_bulletin  import fetch_osim_for_date,  fetch_latest_osim
    from scrapers.euipo_bulletin import fetch_euipo_for_date, fetch_latest_euipo

    if target_date:
        try:
            td = date_type.fromisoformat(target_date)
        except ValueError:
            raise HTTPException(400, f"Dată invalidă: {target_date}. Folosiți formatul YYYY-MM-DD.")
    else:
        td = None

    loop = asyncio.get_event_loop()
    result: dict = {"source": source, "target_date": target_date or "latest"}

    if source in ("osim", "both"):
        if td:
            marks, info = await loop.run_in_executor(None, fetch_osim_for_date, td)
        else:
            marks = await loop.run_in_executor(None, fetch_latest_osim)
            info  = {}
        result["osim"] = {"marks": len(marks), **info}

    if source in ("euipo", "both"):
        from datetime import date as _date_type
        from scrapers.euipo_bulletin import should_run_sync, is_bulletin_cached, is_fetch_in_progress, _in_progress, _date_slug, _prev_working_day
        target_for_check = td or _date_type.today()
        run_sync = should_run_sync(target_for_check) if td else True

        if td and not run_sync:
            # Nu e în cache — descărcarea (15-30 MB, conexiune instabilă) poate
            # depăși limita de 300s a gateway-ului Railway dacă așteptăm sincron.
            # O pornim în fundal și răspundem imediat; clientul verifică progresul
            # prin GET /bulletin-status (reapare acolo cu status "ok_bulletin"
            # când e gata).
            working = _prev_working_day(target_for_check)
            slug    = _date_slug(working)
            if is_fetch_in_progress(target_for_check):
                result["euipo"] = {"status": "processing", "slug": slug,
                                    "message": "Descărcarea e deja în curs — verificați din nou peste ~30s."}
            else:
                _in_progress.add(slug)

                async def _bg_fetch(target=target_for_check, slug=slug):
                    try:
                        await loop.run_in_executor(None, fetch_euipo_for_date, target)
                    finally:
                        _in_progress.discard(slug)

                asyncio.ensure_future(_bg_fetch())
                result["euipo"] = {"status": "processing", "slug": slug,
                                    "message": "Descărcare pornită în fundal — poate dura 1-3 minute. Verificați din nou peste ~30s."}
        else:
            if td:
                # dacă am rulat sincron doar pe motiv de cooldown (nu PDF cache real),
                # sărim peste încercarea de descărcare — mergem direct la API, rapid.
                skip_pdf = not is_bulletin_cached(target_for_check)
                marks, info = await loop.run_in_executor(None, fetch_euipo_for_date, td, skip_pdf)
            else:
                marks = await loop.run_in_executor(None, fetch_latest_euipo)
                info  = {}
            result["euipo"] = {"marks": len(marks), **info}

    # Salvează în baza de date ce s-a adus (doar pentru data cerută explicit)
    if td:
        for src in ("osim", "euipo"):
            if src in result and result[src].get("marks"):
                await loop.run_in_executor(None, _persist_bulletin, src, td.isoformat())

    return result


WATCH_IMAGE_DIR = (
    os.path.join(DATA_DIR, "watch_images") if DATA_DIR
    else os.path.join(os.path.dirname(__file__), "..", "..", "data", "watch_images")
)


@router.post("/import")
def import_excel(file: UploadFile = File(...), default_email: str = Form(""), db: Session = Depends(get_db)):
    if not file.filename.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(400, "Fișierul trebuie să fie .xlsx sau .xls")

    from openpyxl import load_workbook
    import hashlib
    import uuid

    content = file.file.read()
    try:
        wb = load_workbook(io.BytesIO(content), data_only=True)
    except Exception as e:
        raise HTTPException(400, f"Fișier Excel invalid: {e}")

    default_email = (default_email or "").strip()
    if default_email and "@" not in default_email:
        raise HTTPException(400, "Emailul de notificare completat în pagină nu e valid.")

    imported   = []
    skipped    = []
    errors     = []
    duplicates = []
    sheets     = []

    # Identitatea unei mărci deja existente în listă (denumire + clase + imagine,
    # plus nr. depozit/înregistrare/dată depunere pentru diferențiere) — verificată
    # atât față de mărcile deja din DB, cât și față de rândurile deja importate din
    # ACEST fișier (ex. aceeași marcă în două foi).
    existing_keys = [
        {
            "name": w.trademark_name,
            "classes": w.nice_classes or [],
            "image_hash": w.image_hash,
            "application_number": w.application_number,
            "registration_number": w.registration_number,
            "filing_date": w.filing_date,
        }
        for w in db.query(WatchItem).all()
    ]

    # Același nr. de depozit / înregistrare = aceeași marcă, oricum ar arăta logo-ul (ex. tabelul exportat
    # din ProWatch, cu logo-ul de acolo, reimportat peste portofoliul existent).
    have_app = {_num_key(e["application_number"]) for e in existing_keys if e["application_number"]}
    have_reg = {_num_key(e["registration_number"]) for e in existing_keys if e["registration_number"]}

    # Toate foile cu un antet de tabel de mărci (OSIM / EUIPO / template-ul vechi); dacă niciuna
    # nu are antet recunoscut, foaia activă e citită după ordinea veche a coloanelor.
    tables = []
    for ws in wb.worksheets:
        cols = _map_columns(next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ()), legacy=False)
        if cols:
            tables.append((ws, cols))
    if not tables:
        tables = [(wb.active, dict(_LEGACY_COLUMNS))]
    multi = len(tables) > 1

    for ws, cols in tables:
        sheet_count = 0
        images_by_row = _images_by_row(ws, cols.get("image"))

        def _cell(row, field):
            i = cols.get(field)
            return row[i] if i is not None and i < len(row) else None

        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            where = f"{ws.title} — rând {row_idx}" if multi else f"Rând {row_idx}"
            if not row or all(v is None or str(v).strip() == "" for v in row):
                continue

            # Rânduri de notă / exemplu din template și antete repetate în mijlocul foii
            first = str(row[0] or "").strip()
            if first.startswith(("*", "Teritorii", "Imagine:", "câmp", "Notă:", "Nr. Depozit /")) \
                    or first.lower() == "exemplu":
                continue
            if sum(1 for v in row if _header_field(_norm_header(v))) >= 3:
                continue

            # Coloanele se găsesc după antet (vezi _map_columns), nu după poziție.
            nice_classes_raw    = str(_cell(row, "classes") or "").strip()
            trademark_name      = str(_cell(row, "name") or "").strip()
            holder_name         = str(_cell(row, "holder") or "").strip() or str(_cell(row, "applicant") or "").strip()
            representative_name = str(_cell(row, "representative") or "").strip()
            offices_raw         = str(_cell(row, "offices") or "").strip()
            notification_email  = str(_cell(row, "email") or "").strip() or default_email
            frequency_raw       = str(_cell(row, "frequency") or "").strip() or "weekly"
            application_number  = str(_cell(row, "application_number") or "").strip()
            registration_number = str(_cell(row, "registration_number") or "").strip()
            filing_date         = _parse_filing_date(_cell(row, "filing_date"))
            publication_date    = _parse_filing_date(_cell(row, "publication_date"))
            expiry_date         = _parse_filing_date(_cell(row, "expiry_date"))
            status              = str(_cell(row, "status") or "").strip()
            mark_type           = str(_cell(row, "mark_type") or "").strip()
            monitor_like        = _parse_like(_cell(row, "monitor_like"))
            origin_office       = _detect_origin_office(_cell(row, "origin_office"), application_number, ws.title)

            if not trademark_name:
                skipped.append({"row": where, "trademark": application_number or "",
                                "reason": "Marcă pur figurativă (fără denumire) — nu poate fi monitorizată după nume"
                                          if row_idx in images_by_row or "figurat" in _norm_header(mark_type)
                                          else "Denumire marcă lipsă"})
                continue
            if notification_email and "@" not in notification_email:
                errors.append({"row": where, "trademark": trademark_name, "reason": "Email invalid"})
                continue

            nice_classes = _parse_classes(nice_classes_raw)
            if not nice_classes:
                errors.append({"row": where, "trademark": trademark_name, "reason": "Clase NICE invalide sau lipsă"})
                continue

            offices   = _parse_offices(offices_raw) or list(DEFAULT_WATCH_OFFICES)
            frequency = _parse_frequency(frequency_raw)

            image_bytes = images_by_row.get(row_idx)
            image_hash  = hashlib.sha256(image_bytes).hexdigest() if image_bytes else None

            candidate_key = {
                "name": trademark_name, "classes": nice_classes, "image_hash": image_hash,
                "application_number": application_number, "registration_number": registration_number,
                "filing_date": filing_date,
            }
            if (application_number and _num_key(application_number) in have_app) or \
                    (registration_number and _num_key(registration_number) in have_reg):
                duplicates.append({"row": where, "trademark": trademark_name,
                                   "reason": f"Deja în listă — același nr. {application_number or registration_number}"})
                continue
            dup = next((e for e in existing_keys if _is_duplicate_watch(e, candidate_key)), None)
            if dup:
                duplicates.append({
                    "row": where, "trademark": trademark_name,
                    "reason": "Marcă identică (denumire + clase + imagine) deja în listă"
                              + (f" — nr. depozit/înregistrare {dup.get('application_number') or dup.get('registration_number')}"
                                 if (dup.get("application_number") or dup.get("registration_number")) else ""),
                })
                continue

            reference_image = None
            if image_bytes:
                reference_image = f"{uuid.uuid4().hex}.png"
                try:
                    os.makedirs(WATCH_IMAGE_DIR, exist_ok=True)
                    with open(os.path.join(WATCH_IMAGE_DIR, reference_image), "wb") as f:
                        f.write(image_bytes)
                except OSError as e:
                    print(f"[IMPORT] logo neputând fi scris pe disc (rămâne în DB): {e}")

            item = WatchItem(
                trademark_name     = trademark_name,
                holder_name        = holder_name,
                nice_classes       = nice_classes,
                offices            = offices,
                notification_email = notification_email,
                frequency          = frequency,
                reference_image    = reference_image,
                reference_image_data = image_bytes,
                image_hash          = image_hash,
                application_number  = application_number or None,
                registration_number = registration_number or None,
                filing_date         = filing_date or None,
                publication_date    = publication_date or None,
                representative_name = representative_name or None,
                origin_office       = origin_office or None,
                portfolio           = ws.title if multi else None,
                status              = status or None,
                mark_type           = mark_type or None,
                expiry_date         = expiry_date or None,
                monitor_like        = monitor_like,
            )
            db.add(item)
            imported.append({"row": where, "trademark": trademark_name, "email": notification_email})
            sheet_count += 1
            # rândul abia adăugat intră și el în lista de verificare, ca să prindem
            # și duplicate ÎNTRE rândurile acestui fișier, nu doar față de DB
            existing_keys.append(candidate_key)
            if application_number:
                have_app.add(_num_key(application_number))
            if registration_number:
                have_reg.add(_num_key(registration_number))
        sheets.append({"sheet": ws.title, "imported": sheet_count})

    db.commit()

    return {
        "imported":   len(imported),
        "skipped":    len(skipped),
        "errors":     len(errors),
        "duplicates": len(duplicates),
        "sheets":     sheets,
        "details": {
            "imported":   imported,
            "skipped":    skipped,
            "errors":     errors,
            "duplicates": duplicates,
        },
    }


# ── Import în bloc din ProWatch (după titular / reprezentant) ─────────────────

PROWATCH_API = os.environ.get("PROWATCH_API", "https://prowatch.protectmark.ro")
# Stările ProWatch care se monitorizează: mărcile valabile și cererile în curs (nu expirate / respinse).
PROWATCH_STATUSES = {"valabile": ["Valabile"], "cereri": ["Cerere publicată", "Admisă la înregistrare"],
                     "gratie": ["În termen de grație"]}   # expirate, dar încă se pot reînnoi (6 luni)
PROWATCH_MAX = 3000


class PartyImportIn(BaseModel):
    holder:             str  = ""
    representative:     str  = ""
    statuses:           List[str] = ["valabile", "cereri"]
    notification_email: str  = ""
    frequency:          str  = "weekly"
    offices:            List[str] = list(DEFAULT_WATCH_OFFICES)
    dry_run:            bool = True      # întâi previzualizare, apoi importul propriu-zis


def _num_key(v) -> str:
    return re.sub(r"[\s/.-]", "", str(v or "")).upper().lstrip("0")


def _prowatch_marks(holder: str, representative: str, statuses: List[str]) -> Dict[str, dict]:
    """Mărcile ProWatch ale titularului ȘI/SAU reprezentantului — reuniunea celor două căutări,
    fiecare marcă o singură dată (cheia = nr. de depozit din ProWatch); `criteria` spune după ce s-a găsit."""
    import requests
    out: Dict[str, dict] = {}
    for crit, value in (("titular", holder), ("reprezentant", representative)):
        if not value:
            continue
        for st in statuses:
            page = 1
            while True:
                params = {"holder" if crit == "titular" else "representative": value,
                          "status": st, "page": page, "size": 100}
                try:
                    r = requests.get(f"{PROWATCH_API}/api/search", params=params, timeout=60)
                except Exception as e:
                    raise HTTPException(502, f"ProWatch nu răspunde: {type(e).__name__}")
                if r.status_code != 200:
                    raise HTTPException(502, f"ProWatch: {r.text[:200]}")
                data = r.json()
                for m in data.get("results") or []:
                    item = out.setdefault(m["app_number"], dict(m, criteria=[]))
                    if crit not in item["criteria"]:
                        item["criteria"].append(crit)
                if len(out) > PROWATCH_MAX:
                    raise HTTPException(400, f"Peste {PROWATCH_MAX} de mărci — restrângeți căutarea "
                                             f"(numele complet al titularului / reprezentantului).")
                if page * data.get("size", 100) >= data.get("total", 0):
                    break
                page += 1
    return out


def _prowatch_logo(path: str) -> Optional[bytes]:
    import requests
    try:
        r = requests.get(PROWATCH_API + path, timeout=30)
        return r.content if r.status_code == 200 and r.content else None
    except Exception:
        return None


@router.post("/import-prowatch")
def import_prowatch(body: PartyImportIn, db: Session = Depends(get_db)):
    """Adăugare în bloc din ProWatch (mărcile OSIM) după numele titularului și/sau reprezentantului.
    O marcă găsită după ambele criterii intră o singură dată; mărcile deja monitorizate (același nr.
    de depozit / înregistrare, sau aceeași denumire + clase + imagine) nu se adaugă din nou."""
    import hashlib
    import uuid
    from concurrent.futures import ThreadPoolExecutor

    holder, rep = body.holder.strip(), body.representative.strip()
    if len(holder) < 3 and len(rep) < 3:
        raise HTTPException(400, "Completați numele titularului și/sau al reprezentantului (minimum 3 caractere).")
    statuses = [s for k in body.statuses for s in PROWATCH_STATUSES.get(k, [])]
    if not statuses:
        raise HTTPException(400, "Alegeți cel puțin o categorie: mărci valabile, cereri în curs și/sau în termen de grație.")
    email = body.notification_email.strip()      # opțional, ca la importul Excel
    if not body.dry_run and email and "@" not in email:
        raise HTTPException(400, "Emailul de notificare nu este valid.")

    found = _prowatch_marks(holder, rep, statuses)

    existing = db.query(WatchItem).all()
    have_app = {_num_key(w.application_number) for w in existing if w.application_number}
    have_reg = {_num_key(w.registration_number) for w in existing if w.registration_number}
    existing_keys = [{"name": w.trademark_name, "classes": w.nice_classes or [], "image_hash": w.image_hash,
                      "application_number": w.application_number, "registration_number": w.registration_number,
                      "filing_date": w.filing_date} for w in existing]

    new, duplicates, skipped = [], [], []
    for m in sorted(found.values(), key=lambda x: (x.get("name") or "").lower()):
        app = m.get("deposit") if m["app_number"].startswith("R") else m.get("app")
        app = app or ""
        reg = m.get("reg_number") or ""
        label = {"trademark": m.get("name") or "", "app": app, "reg": reg, "criteria": m["criteria"],
                 "status": m.get("status") or "", "classes": m.get("classes") or []}
        if not (m.get("name") or "").strip():
            skipped.append(dict(label, reason="Marcă figurativă fără denumire — nu poate fi monitorizată după nume"))
            continue
        if not m.get("classes"):
            skipped.append(dict(label, reason="Fără clase Nisa în ProWatch"))
            continue
        if (app and _num_key(app) in have_app) or (reg and _num_key(reg) in have_reg):
            duplicates.append(dict(label, reason="Deja în lista de monitorizare (același nr.)"))
            continue
        cand = {"name": m["name"], "classes": [str(c) for c in m["classes"]], "image_hash": None,
                "application_number": app, "registration_number": reg, "filing_date": m.get("filing_date") or ""}
        if any(_is_duplicate_watch(e, cand) for e in existing_keys if not e["image_hash"]):
            duplicates.append(dict(label, reason="Marcă identică (denumire + clase) deja în listă"))
            continue
        new.append((m, label, app, reg))
        if app:
            have_app.add(_num_key(app))
        if reg:
            have_reg.add(_num_key(reg))

    both = sum(1 for m in found.values() if len(m["criteria"]) > 1)
    result = {"found": len(found), "found_both": both, "to_import": len(new), "duplicates": len(duplicates),
              "skipped": len(skipped), "imported": 0,
              "details": {"to_import": [x[1] for x in new], "duplicates": duplicates, "skipped": skipped}}
    if body.dry_run:
        return result

    with ThreadPoolExecutor(8) as ex:
        logos = list(ex.map(lambda x: _prowatch_logo(x[0]["image"]) if x[0].get("image") else None, new))
    offices = _parse_offices(",".join(body.offices)) or list(DEFAULT_WATCH_OFFICES)
    frequency = _parse_frequency(body.frequency)
    portfolio = " / ".join(v for v in (holder, rep) if v)[:120]
    for (m, label, app, reg), logo in zip(new, logos):
        db.add(WatchItem(
            trademark_name=m["name"].strip(), holder_name=m.get("holder") or "",
            nice_classes=[str(c) for c in m["classes"]], offices=offices, notification_email=email,
            frequency=frequency, reference_image_data=logo,
            reference_image=f"{uuid.uuid4().hex}.png" if logo else None,
            image_hash=hashlib.sha256(logo).hexdigest() if logo else None,
            application_number=app or None, registration_number=reg or None,
            filing_date=m.get("filing_date") or None, publication_date=m.get("publication_date") or None,
            representative_name=m.get("representative") or None, origin_office="OSIM",
            portfolio=f"ProWatch: {portfolio}", status=m.get("status") or None,
            mark_type=m.get("mark_type") or None, expiry_date=m.get("expiry_date") or None))
    db.commit()
    result["imported"] = len(new)
    return result


PROWATCH_XLS_HEADERS = [
    "Nr Crt", "Denumire marcă", "Reprezentare marcă", "Clase Nisa", "Nr. marcă înregistrată", "Nr. Depozit",
    "Dată de depozit", "Dată înregistrare marcă", "Data expirării", "Tip marcă", "Stare marcă", "Titular",
    "Reprezentant", "Găsită după", "Deja monitorizată", "Prag similaritate (opțional, implicit 0.6)",
    "Email notificare (opțional)",
]


def _logo_png(data: Optional[bytes], box: int = 70) -> Optional[bytes]:
    from PIL import Image as PILImage
    try:
        im = PILImage.open(io.BytesIO(data))
        im.thumbnail((box * 2, box))
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA")
        out = io.BytesIO()
        im.save(out, "PNG")
        return out.getvalue()
    except Exception:
        return None


@router.get("/prowatch-excel")
def prowatch_excel(holder: str = "", representative: str = "", statuses: str = "valabile,cereri",
                   db: Session = Depends(get_db)):
    """Mărcile ProWatch ale titularului și/sau reprezentantului într-un tabel Excel în formatul de
    import (foaia OSIM, cu logo-urile) — se poate completa / corecta și importa apoi cu „Import Excel”."""
    from concurrent.futures import ThreadPoolExecutor
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
    from openpyxl.drawing.xdr import XDRPositiveSize2D
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    holder, representative = holder.strip(), representative.strip()
    if len(holder) < 3 and len(representative) < 3:
        raise HTTPException(400, "Completați numele titularului și/sau al reprezentantului (minimum 3 caractere).")
    sts = [s for k in statuses.split(",") for s in PROWATCH_STATUSES.get(k.strip(), [])]
    if not sts:
        raise HTTPException(400, "Alegeți cel puțin o categorie: mărci valabile și/sau cereri în curs.")
    found = sorted(_prowatch_marks(holder, representative, sts).values(),
                   key=lambda x: (x.get("name") or "~").lower())
    existing = db.query(WatchItem.application_number, WatchItem.registration_number).all()
    have_app = {_num_key(a) for a, _ in existing if a}
    have_reg = {_num_key(r) for _, r in existing if r}
    with ThreadPoolExecutor(8) as ex:
        logos = list(ex.map(lambda m: _logo_png(_prowatch_logo(m["image"])) if m.get("image") else None, found))

    head_fill, head_font = PatternFill("solid", fgColor="1A3C5E"), Font(bold=True, color="FFFFFF", size=11)
    side = Side(style="thin", color="BBBBBB")
    border = Border(left=side, right=side, top=side, bottom=side)
    wb = Workbook()
    ws = wb.active
    ws.title = (re.sub(r"[\[\]:*?/\\]", " ", " - ".join(v for v in (holder, representative) if v))[:24] + " OSIM").strip()
    widths = {"Denumire marcă": 32, "Reprezentare marcă": 22, "Clase Nisa": 14, "Titular": 36, "Reprezentant": 30,
              "Găsită după": 22, "Stare marcă": 20, "Email notificare (opțional)": 28}
    for c, h in enumerate(PROWATCH_XLS_HEADERS, start=1):
        cell = ws.cell(row=1, column=c, value=h)
        cell.fill, cell.font, cell.border = head_fill, head_font, border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[cell.column_letter].width = widths.get(h, 16)
    ws.row_dimensions[1].height = 36
    ws.freeze_panes = "A2"
    img_col = PROWATCH_XLS_HEADERS.index("Reprezentare marcă") + 1
    for i, (m, logo) in enumerate(zip(found, logos), start=1):
        row = i + 1
        app = (m.get("deposit") if m["app_number"].startswith("R") else m.get("app")) or ""
        reg = m.get("reg_number") or ""
        monitored = (app and _num_key(app) in have_app) or (reg and _num_key(reg) in have_reg)
        vals = [i, m.get("name") or "", "", ", ".join(str(c) for c in m.get("classes") or []), reg, app,
                m.get("filing_date") or "", m.get("reg_date") or "", m.get("expiry_date") or "",
                m.get("mark_type") or "", m.get("status") or "", m.get("holder") or "", m.get("representative") or "",
                " + ".join(m["criteria"]), "DA" if monitored else "NU", "", ""]
        for c, v in enumerate(vals, start=1):
            cell = ws.cell(row=row, column=c, value=v)
            cell.border = border
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        if logo:
            try:
                img = XLImage(io.BytesIO(logo))
                # Logo-ul centrat în celulă: decalaj de la colțul ei (lățime coloană ~7 px / caracter + 5,
                # rând de 56 pt = 75 px).
                cw, rh = int(widths["Reprezentare marcă"] * 7 + 5), 75
                emu = 9525
                marker = AnchorMarker(col=img_col - 1, colOff=max(0, (cw - img.width) // 2) * emu,
                                      row=row - 1, rowOff=max(0, (rh - img.height) // 2) * emu)
                img.anchor = OneCellAnchor(_from=marker, ext=XDRPositiveSize2D(img.width * emu, img.height * emu))
                ws.add_image(img)
            except Exception:
                pass
        ws.row_dimensions[row].height = 56
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = re.sub(r"[^A-Za-z0-9_-]+", "_", f"mărci_{holder or representative}")[:60] + ".xlsx"
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{fname}"'})
