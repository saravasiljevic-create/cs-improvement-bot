"""
CSM-Steuerung ↔ Planhat Sync (Betreuungsmodell).

Das CSM-Steuerungs-Dashboard (claude.ai Artifact) kann nicht direkt mit dem Bot
sprechen. Ein Google Sheet „CSM-Steuerung Sync“ dient deshalb als Zwischenablage:

  Tab „Zuordnungen“   (A–H)  ← Dashboard hängt Zeilen an, der Bot setzt Status/Erledigt am/Meldung
      Zeitpunkt | Planhat-ID | Kunde | Betreuungsmodell | von | Status | Erledigt am | Meldung
  Tab „Planhat-Stand“        ← Bot schreibt bei jedem Lauf alle Kunden komplett neu

Der Bot schreibt in Planhat AUSSCHLIESSLICH das Custom-Feld „Betreuungsmodell“.
Owner und alle anderen Felder bleiben unangetastet.

Triggered via POST /csm-sync (Cloud Scheduler, alle 15 Minuten), Header X-Sync-Token.
"""

import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

PLANHAT_API_TOKEN = os.environ.get('PLANHAT_API_KEY', '') or os.environ.get('PLANHAT_API_TOKEN', '')
PLANHAT_BASE_URL = 'https://api.planhat.com'

CSM_SYNC_SHEET_ID = os.environ.get('CSM_SYNC_SHEET_ID', '').strip()
SHEETS_SCOPES = ['https://www.googleapis.com/auth/spreadsheets']

TAB_ZUORDNUNGEN = 'Zuordnungen'
TAB_STAND = 'Planhat-Stand'

FIELD_BETREUUNGSMODELL = 'Betreuungsmodell'
ALLOWED_VALUES = {
    'success planning': 'Success Planning',
    'success activation': 'Success Activation',
    '': '',  # leer = Feld in Planhat leeren
}

STATUS_OFFEN = 'offen'
STATUS_ERSETZT = 'ersetzt'
STATUS_OK = 'in Planhat'
STATUS_FEHLER = 'Fehler'

STAND_HEADER = ['id', 'bm', 'owner', 'phase', 'mrr', 'health', 'pas', 'risk',
                'cancelDays', 'cs', 'tier', 'stand']

PAGE_LIMIT = 2000
MAX_PAGES = 50  # Sicherheitsnetz gegen Endlosschleifen

TZ = ZoneInfo('Europe/Berlin')


def _now() -> str:
    return datetime.now(TZ).strftime('%Y-%m-%d %H:%M')


def _planhat_headers() -> dict:
    return {'Authorization': f'Bearer {PLANHAT_API_TOKEN}'}


def _sheets_service():
    """Sheets API über Application Default Credentials (Cloud-Run-Dienstkonto)."""
    import google.auth
    from googleapiclient.discovery import build

    creds, _ = google.auth.default(scopes=SHEETS_SCOPES)
    return build('sheets', 'v4', credentials=creds, cache_discovery=False)


# ---------------------------------------------------------------------------
# Schritt 1: Zuordnungen → Planhat
# ---------------------------------------------------------------------------

def _read_zuordnungen(svc) -> list[tuple[int, list]]:
    """Liefert [(sheet_zeilennummer, [A..H])] ab Zeile 2."""
    resp = svc.spreadsheets().values().get(
        spreadsheetId=CSM_SYNC_SHEET_ID,
        range=f'{TAB_ZUORDNUNGEN}!A2:H',
    ).execute()
    rows = resp.get('values', []) or []
    out = []
    for i, row in enumerate(rows):
        padded = [str(c) if c is not None else '' for c in row] + [''] * (8 - len(row))
        out.append((i + 2, padded[:8]))
    return out


def _put_betreuungsmodell(planhat_id: str, wert: str) -> tuple[bool, str]:
    """Schreibt NUR custom.Betreuungsmodell. Leer → null (Feld leeren)."""
    try:
        resp = requests.put(
            f'{PLANHAT_BASE_URL}/companies/{planhat_id}',
            headers=_planhat_headers(),
            json={'custom': {FIELD_BETREUUNGSMODELL: wert or None}},
            timeout=15,
        )
    except requests.RequestException as e:
        return False, f'Planhat nicht erreichbar ({type(e).__name__})'
    if resp.ok:
        return True, ''
    return False, f'Planhat HTTP {resp.status_code}: {(resp.text or "")[:120]}'


def process_zuordnungen(svc) -> dict:
    rows = _read_zuordnungen(svc)
    offen = [(nr, r) for nr, r in rows if r[5].strip().lower() == STATUS_OFFEN]

    # je Planhat-ID nur die letzte offene Zeile (Sheet-Reihenfolge = Anhänge-Reihenfolge)
    latest: dict[str, int] = {}
    for nr, r in offen:
        pid = r[1].strip()
        if pid:
            latest[pid] = nr

    updates: list[tuple[int, str, str, str]] = []  # (zeile, status, erledigt_am, meldung)
    geschrieben = fehler = ersetzt = 0

    for nr, r in offen:
        pid = r[1].strip()
        ts = _now()
        if not pid:
            updates.append((nr, STATUS_FEHLER, ts, 'Planhat-ID fehlt'))
            fehler += 1
            continue
        if latest[pid] != nr:
            updates.append((nr, STATUS_ERSETZT, ts, f'ersetzt durch Zeile {latest[pid]}'))
            ersetzt += 1
            continue
        roh = r[3].strip()
        if roh.lower() not in ALLOWED_VALUES:
            updates.append((nr, STATUS_FEHLER, ts, 'ungültiger Wert'))
            fehler += 1
            continue
        ok, meldung = _put_betreuungsmodell(pid, ALLOWED_VALUES[roh.lower()])
        if ok:
            updates.append((nr, STATUS_OK, _now(), ''))
            geschrieben += 1
        else:
            logger.warning(f'CSM-Sync: Planhat-Update für {pid} fehlgeschlagen: {meldung}')
            updates.append((nr, STATUS_FEHLER, _now(), meldung))
            fehler += 1

    if updates:
        svc.spreadsheets().values().batchUpdate(
            spreadsheetId=CSM_SYNC_SHEET_ID,
            body={
                'valueInputOption': 'RAW',
                'data': [
                    {'range': f'{TAB_ZUORDNUNGEN}!F{nr}:H{nr}', 'values': [[st, ts, msg]]}
                    for nr, st, ts, msg in updates
                ],
            },
        ).execute()

    return {'offen': len(offen), 'geschrieben': geschrieben, 'fehler': fehler, 'ersetzt': ersetzt}


# ---------------------------------------------------------------------------
# Schritt 2: Planhat → Tab „Planhat-Stand“
# ---------------------------------------------------------------------------

def fetch_all_companies() -> list[dict]:
    companies: list[dict] = []
    for page in range(MAX_PAGES):
        resp = requests.get(
            f'{PLANHAT_BASE_URL}/companies',
            headers=_planhat_headers(),
            params={'limit': PAGE_LIMIT, 'offset': page * PAGE_LIMIT},
            timeout=60,
        )
        resp.raise_for_status()
        batch = resp.json() or []
        companies.extend(batch)
        if len(batch) < PAGE_LIMIT:
            break
    else:
        logger.warning(f'CSM-Sync: MAX_PAGES ({MAX_PAGES}) erreicht — Liste evtl. unvollständig')
    return companies


def _cell(v):
    if v is None:
        return ''
    if isinstance(v, (list, tuple)):
        return ', '.join(str(x) for x in v)
    if isinstance(v, dict):
        return str(v)
    return v


def build_stand_rows(companies: list[dict], stand: str) -> list[list]:
    rows = [STAND_HEADER]
    for c in companies:
        if c.get('status') != 'customer':
            continue
        custom = c.get('custom') or {}
        rows.append([_cell(x) for x in (
            c.get('_id'),
            custom.get('Betreuungsmodell'),
            c.get('owner'),
            c.get('phase'),
            c.get('mrr'),
            c.get('h'),
            custom.get('Product Adoption Score'),
            custom.get('Risk Score'),
            custom.get('Days Until Last Possible Cancellation Date'),
            custom.get('CS Package'),
            custom.get('Tier'),
            stand,
        )])
    return rows


def write_stand(svc, rows: list[list]) -> None:
    values = svc.spreadsheets().values()
    values.clear(spreadsheetId=CSM_SYNC_SHEET_ID, range=TAB_STAND, body={}).execute()
    values.update(
        spreadsheetId=CSM_SYNC_SHEET_ID,
        range=f'{TAB_STAND}!A1',
        valueInputOption='RAW',
        body={'values': rows},
    ).execute()


# ---------------------------------------------------------------------------

def run_csm_sync() -> dict:
    if not CSM_SYNC_SHEET_ID:
        logger.error('CSM_SYNC_SHEET_ID not set')
        return {'error': 'missing CSM_SYNC_SHEET_ID'}
    if not PLANHAT_API_TOKEN:
        logger.error('PLANHAT_API_TOKEN not set')
        return {'error': 'missing planhat token'}

    svc = _sheets_service()
    summary = process_zuordnungen(svc)

    stand = _now()
    try:
        companies = fetch_all_companies()
    except Exception as e:
        # Stand-Tab nicht leeren, wenn Planhat nicht lieferbar ist
        logger.exception('CSM-Sync: Planhat-Companies konnten nicht geladen werden')
        summary.update({'kunden_im_stand': None, 'stand_fehler': type(e).__name__})
        return summary

    rows = build_stand_rows(companies, stand)
    write_stand(svc, rows)
    summary.update({'kunden_im_stand': len(rows) - 1, 'companies_gesamt': len(companies), 'stand': stand})
    logger.info(f'CSM-Sync done: {summary}')
    return summary
