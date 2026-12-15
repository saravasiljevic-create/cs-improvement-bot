"""
Sandbox-Anfrage-Flow: Intent-Erkennung, Parsing, Chargebee/Planhat-Lookup (read-only),
Preis-/Text-Mapping und E-Mail-/Slack-Block-Builder.

Spiegelt bewusst die Struktur und Konventionen von vertragsanpassung_handler.py.
"""
import difflib
import json
import logging
import os
import re

import requests

from config import CHARGEBEE_SITE, CS_ADMIN_USER_IDS
from text_utils import extract_company_name
from vertragsanpassung_handler import (
    _chargebee_customer_search,
    _names_match,
    detect_vertragsanpassung,
)

logger = logging.getLogger(__name__)

PLANHAT_BASE_URL = 'https://api.planhat.com'

# ---------------------------------------------------------------------------
# Intent Detection
# ---------------------------------------------------------------------------

# Starke Signale — 3 Punkte je Treffer
_STRONG = [
    r'sandbox\s*einrichten',
    r'sandbox\s*anlegen',
    r'sandbox\s*für',
    r'spiegelung\s*einrichten',
    r'spiegelung\s*auf.*sandbox',
]

# Mittlere Signale — 1 Punkt je Treffer
_MEDIUM = [
    r'\bsandbox\b',
    r'\bspiegelung\b',
    r'\btestumgebung\b',
]


def detect_sandbox_request(text: str) -> bool:
    """Gibt True zurück wenn der Text mit hoher Konfidenz eine Sandbox-Anfrage ist.

    Feuert nie gleichzeitig mit dem Vertragsanpassungs-Flow — die beiden Intents
    schließen sich gegenseitig aus.
    """
    if detect_vertragsanpassung(text):
        return False
    t = text.lower()
    score = sum(3 for p in _STRONG if re.search(p, t))
    score += sum(1 for p in _MEDIUM if re.search(p, t))
    return score >= 3


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_SPIEGELUNG_MENTION_RE = re.compile(r'\bspiegelung\b|\bmirror\w*\b', re.IGNORECASE)
_CUSTOM_CODE_RE = re.compile(r'\bcustom\s*code\b', re.IGNORECASE)
_CUSTOM_CODE_NEGATIVE_RE = re.compile(
    r'\bcustom\s*code\b[^.\n]{0,40}?\b(?:kein|nicht|ohne|nein|no|not)\b'
    r'|\b(?:kein|nicht|ohne|nein|no|not)\b[^.\n]{0,40}?\bcustom\s*code\b',
    re.IGNORECASE,
)
_CUSTOM_CODE_POSITIVE_RE = re.compile(
    r'\bcustom\s*code\b[^.\n]{0,40}?\b(?:ja|auch|ebenfalls|mit|übertragen|migrieren|yes)\b'
    r'|\b(?:ja|auch|ebenfalls|mit|übertragen|migrieren|yes)\b[^.\n]{0,40}?\bcustom\s*code\b',
    re.IGNORECASE,
)


# Fallback wenn extract_company_name() nichts findet (kein Label wie "Kunde: X", kein
# Rechtsform-Suffix wie GmbH/AG/...) — live bestätigt: reale Chargebee-Firmennamen wie
# "Wellnest" tragen oft gar keine Rechtsform. Nutzt die typische Formulierung dieses
# Flows ("sandbox für X" / "spiegelung für X"), NICHT in text_utils.py ergänzt, um die
# produktiv genutzte Vertragsanpassungs-Namenserkennung nicht zu beeinflussen.
_SANDBOX_NAME_FALLBACK_RE = re.compile(
    r'\b(?:sandbox|spiegelung)\b\s+(?:für|fuer)\s+(.+)', re.IGNORECASE,
)
_TRAILING_ACTION_RE = re.compile(
    r'\s+(?:anlegen|einrichten|erstellen|einzurichten|anzulegen|bitte|please|'
    r'haben|möchte|wollen|will|anfragen|anfordern|beantragen|bestellen)\b.*$',
    re.IGNORECASE,
)


# Typografische und gerade Anführungszeichen, die CSMs gern um den Firmennamen setzen
# (live 14.12.2026: Suche nach '“Conceptfood …”' lief ins Leere, weil die Zeichen
# mitgesucht wurden).
_QUOTE_CHARS = '"\'„“”‚‘’«»‹›`´'


def clean_sandbox_customer_name(name: str | None) -> str | None:
    """Entfernt Anführungszeichen, Satzzeichen am Rand und angehängte Aktionswörter
    ('… anfragen', '… anlegen bitte') aus einem Firmennamen."""
    if not name:
        return name
    cleaned = name.strip()
    for ch in _QUOTE_CHARS:
        cleaned = cleaned.replace(ch, '')
    cleaned = _TRAILING_ACTION_RE.sub('', cleaned).strip()
    cleaned = cleaned.strip('.,!?:; ').strip()
    return cleaned or None


def _extract_company_name_sandbox_fallback(text: str) -> str | None:
    m = _SANDBOX_NAME_FALLBACK_RE.search(text)
    if not m:
        return None
    raw = m.group(1).strip()
    raw = _TRAILING_ACTION_RE.sub('', raw).strip()
    raw = raw.strip('.,!? ').strip()
    return raw or None


def parse_sandbox_request(text: str) -> dict:
    """Extrahiert strukturierte Felder aus einer Sandbox-Anfrage im Freitext."""
    wants_spiegelung = bool(_SPIEGELUNG_MENTION_RE.search(text))

    custom_code: bool | None = None
    if _CUSTOM_CODE_RE.search(text):
        if _CUSTOM_CODE_NEGATIVE_RE.search(text):
            custom_code = False
        elif _CUSTOM_CODE_POSITIVE_RE.search(text):
            custom_code = True
        else:
            custom_code = None

    customer_name = clean_sandbox_customer_name(
        extract_company_name(text) or _extract_company_name_sandbox_fallback(text)
    )

    return {
        'customer_name': customer_name,
        'wants_spiegelung': wants_spiegelung,
        'custom_code': custom_code,
    }


# ---------------------------------------------------------------------------
# Chargebee-Lookup (read-only)
# ---------------------------------------------------------------------------

def get_chargebee_contact_email(customer_name: str, api_key: str, site: str) -> dict | None:
    """Sucht den Chargebee-Kunden und liefert die Decider-Kontakt-E-Mail + Vorname.

    Gibt None zurück wenn kein Treffer gefunden wurde, oder
    {'ambiguous': True, 'candidates': [...]} bei mehreren Treffern — niemals raten.
    """
    base = f"https://{site}.chargebee.com/api/v2"
    auth = (api_key, '')
    customer_name = clean_sandbox_customer_name(customer_name) or ''
    try:
        customers = _chargebee_customer_search(base, auth, customer_name, lenient=True)
    except Exception as e:
        logger.warning(f"get_chargebee_contact_email({customer_name!r}) failed: {e}")
        return None

    if not customers:
        # Kein exakter Treffer: ähnliche Namen vorschlagen (z.B. Tippfehler
        # 'Schreinermacher' statt 'Schreinemacher', live 14.12.2026). Nie raten —
        # auch ein einzelner ähnlicher Treffer wird nur als Rückfrage angeboten.
        similar = _chargebee_similar_customers(base, auth, customer_name)
        if similar:
            return {
                'ambiguous': True,
                'similar': True,
                'candidates': [
                    {
                        'company': c.get('company'),
                        'customer_id': c.get('id'),
                        'email': c.get('email'),
                    }
                    for c in similar
                ],
            }
        return None
    if len(customers) > 1:
        # Company-Name allein reicht zur Unterscheidung oft nicht (z.B. zwei
        # Kunden-Datensätze mit identischem Anzeigenamen) — Kunden-ID + E-Mail
        # mitgeben, damit der CSM per Link/ID eindeutig disambiguieren kann.
        return {
            'ambiguous': True,
            'candidates': [
                {
                    'company': c['customer'].get('company'),
                    'customer_id': c['customer'].get('id'),
                    'email': c['customer'].get('email'),
                }
                for c in customers
            ],
        }

    customer = customers[0]['customer']
    return _chargebee_customer_to_result(customer)


_SIMILAR_NAME_MIN_RATIO = 0.85


def _chargebee_similar_customers(base: str, auth: tuple, customer_name: str) -> list:
    """Sucht per starts_with auf das erste Wort und liefert Kunden, deren Firmenname
    dem Suchnamen sehr ähnlich ist (difflib-Ratio >= 0.85), bestes Match zuerst."""
    first_word = customer_name.split()[0] if customer_name else ''
    if len(first_word) < 3:
        return []
    try:
        resp = requests.get(
            f"{base}/customers",
            params={'company[starts_with]': first_word, 'limit': 100},
            auth=auth, timeout=10,
        )
        if not resp.ok:
            return []
        customers = [c['customer'] for c in resp.json().get('list', [])]
    except Exception as e:
        logger.warning(f"Chargebee similar search ({first_word!r}) failed: {e}")
        return []
    search_lower = customer_name.lower()
    scored = []
    for c in customers:
        company = (c.get('company') or '').strip()
        if not company:
            continue
        ratio = difflib.SequenceMatcher(None, search_lower, company.lower()).ratio()
        if ratio >= _SIMILAR_NAME_MIN_RATIO:
            scored.append((ratio, c))
    scored.sort(key=lambda x: x[0], reverse=True)
    logger.info(f"Chargebee ähnliche Namen zu {customer_name!r}: {[(round(r, 2), c.get('company')) for r, c in scored]}")
    return [c for _, c in scored[:5]]


def _chargebee_customer_to_result(customer: dict) -> dict:
    """Baut das einheitliche Rückgabe-Dict aus einem rohen Chargebee-Customer-Objekt —
    gemeinsam genutzt vom namensbasierten und vom ID-basierten Lookup."""
    billing_address = customer.get('billing_address') or {}
    return {
        'email': customer.get('email'),
        'first_name': billing_address.get('first_name'),
        'company': customer.get('company'),
        'customer_id': customer.get('id'),
        'debit_number': customer.get('cf_debit_number'),
    }


def get_chargebee_contact_email_by_id(customer_id: str, api_key: str, site: str) -> dict | None:
    """Direkter Lookup per Chargebee-Kunden-ID (z.B. aus einem gepasteten
    .../d/customers/{id}-Link) — GET /customers/{id}, keine Mehrdeutigkeit möglich."""
    base = f"https://{site}.chargebee.com/api/v2"
    auth = (api_key, '')
    try:
        resp = requests.get(f"{base}/customers/{customer_id}", auth=auth, timeout=10)
        if not resp.ok:
            # Oft wird statt der Kunden- die Subscription-ID genannt → Kunde darüber auflösen.
            sub = requests.get(f"{base}/subscriptions/{customer_id}", auth=auth, timeout=10)
            if not sub.ok:
                return None
            cid = (sub.json().get('subscription') or {}).get('customer_id')
            if not cid:
                return None
            resp = requests.get(f"{base}/customers/{cid}", auth=auth, timeout=10)
            if not resp.ok:
                return None
        customer = resp.json().get('customer') or {}
    except Exception as e:
        logger.warning(f"get_chargebee_contact_email_by_id({customer_id!r}) failed: {e}")
        return None
    if not customer:
        return None
    return _chargebee_customer_to_result(customer)


# Erkennt einen direkt gepasteten Chargebee-Kunden- oder Planhat-Firmen-Link im
# Text — damit der CSM bei Mehrdeutigkeit/keinem Treffer einfach den Link zum
# richtigen Datensatz schicken kann, statt (erfolglos) nochmal den Namen zu tippen.
# Nur echte ID-Zeichen: Slack kürzt Link-Labels mit „…“ ("…/d/customers/…"), das darf nicht als ID gelten.
_CB_CUSTOMER_URL_RE = re.compile(r'chargebee\.com/d/customers/(?P<id>[A-Za-z0-9_-]{5,})', re.IGNORECASE)
_PLANHAT_PROFILE_URL_RE = re.compile(r'planhat\.com/\S*[?&]profile=Company\.(?P<id>[a-zA-Z0-9]+)', re.IGNORECASE)
# Nackte Chargebee-Kunden-ID ohne Link ("die Chargebee-ID lautet 198epbVSqKmM22Aix").
# Chargebee-IDs sind 14–20 Zeichen, gemischt Groß/Klein mit Ziffern — so werden normale
# Wörter und Debitorennummern nicht erfasst. Ob die ID existiert, prüft der Lookup selbst.
_CB_BARE_ID_RE = re.compile(
    r'(?<![\w/.-])(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[a-z])(?=[A-Za-z0-9]*[A-Z])(?P<id>[A-Za-z0-9]{14,20})(?![\w/.-])'
)


def extract_direct_references(text: str) -> dict:
    """Extrahiert eine Chargebee-Kunden-ID und/oder Planhat-Firmen-ID aus gepasteten
    Links im Text (Chargebee-ID auch ohne Link). Leeres Dict wenn keiner der beiden Link-Typen gefunden wurde."""
    result = {}
    m = _CB_CUSTOMER_URL_RE.search(text) or _CB_BARE_ID_RE.search(text)
    if m:
        result['chargebee_customer_id'] = m.group('id')
    m = _PLANHAT_PROFILE_URL_RE.search(text)
    if m:
        result['planhat_id'] = m.group('id')
    return result


# ---------------------------------------------------------------------------
# Planhat-Lookup (read-only)
# ---------------------------------------------------------------------------

def _planhat_find_by_external_id(debit_number, api_token: str) -> dict | None:
    """Direkter Lookup über Planhats extid-Shortcut (GET /companies/extid-{externalId}) —
    ein einzelner, exakter Call statt seitenweisem Scannen. Siehe git-Historie
    (Commit 10d2921 'Fix Planhat lookup: use extid- direct endpoint instead of
    full scan', ursprünglich in opos_handler.py, jetzt im ausgelagerten
    opos-sperrpruefung-bot-Repo) — dieselbe Erkenntnis gilt hier 1:1."""
    headers = {'Authorization': f'Bearer {api_token}'}
    try:
        resp = requests.get(
            f'{PLANHAT_BASE_URL}/companies/extid-{debit_number}',
            headers=headers, timeout=15,
        )
        if resp.ok and isinstance(resp.json(), dict) and resp.json().get('_id'):
            return resp.json()
    except Exception as e:
        logger.warning(f"Planhat extid lookup failed for {debit_number}: {e}")
    return None


def _planhat_find_by_name_scan(customer_name: str, api_token: str) -> list:
    """Fallback nur wenn keine Debitorennummer vorliegt: Planhats /companies-
    Listenendpoint unterstützt KEINEN serverseitigen Namensfilter (Doku-Recherche
    2026-08-14, siehe Commit 10d2921) — 'companyName'-Query-Parameter wird
    schlicht ignoriert und liefert immer dieselbe Default-Seite zurück. Deshalb
    hier client-seitiger Abgleich über die komplette Liste (limit=5000/Seite,
    Planhats Maximum) statt eines (nicht-funktionierenden) Serverfilters."""
    headers = {'Authorization': f'Bearer {api_token}'}
    matches = []
    for offset in range(0, 20000, 5000):
        try:
            resp = requests.get(
                f'{PLANHAT_BASE_URL}/companies',
                params={'limit': 5000, 'offset': offset},
                headers=headers, timeout=20,
            )
            if not resp.ok:
                break
            page = resp.json()
        except Exception as e:
            logger.warning(f"Planhat name-scan page (offset={offset}) failed: {e}")
            break
        if not page:
            break
        search_lower = customer_name.lower()
        matches.extend(c for c in page if _names_match(search_lower, c.get('name')))
        if len(page) < 5000:
            break
    return matches


def _planhat_company_to_result(company: dict) -> dict:
    """Baut das einheitliche Rückgabe-Dict aus einem rohen Planhat-Company-Objekt —
    gemeinsam genutzt von allen drei Lookup-Wegen (extid, Namens-Scan, direkte ID)."""
    custom = company.get('custom') or {}
    sandbox_raw = custom.get('Sandbox')
    spiegelung_raw = custom.get('Sandbox Spiegelung')
    cs_package = custom.get('CS Package')
    # HubSpot-Kontakt-Link liegt (live verifiziert) unter custom.Hubspot, nicht
    # top-level — für den CSM-Hinweis "Chargebee-Kontakt auch in HubSpot prüfen".
    hubspot_url = custom.get('Hubspot')
    # Planhat pflegt die Chargebee-Kunden-ID als eigenes custom-Feld — nützlich um
    # bei einem direkt gepasteten Planhat-Link auch ohne Namenssuche den passenden
    # Chargebee-Kontakt zu finden (siehe get_planhat_sandbox_fields_by_id).
    cb_customer_id = custom.get('CB Customer ID')
    # 'products' ist ein Top-Level-Feld (Chargebee-Sync), keine custom-Property —
    # listet aktive Item-Price-IDs, z.B. "sandbox-monthly-contract-monthly-payment".
    # Damit erkennen wir zuverlässig, ob der Kunde bereits eine Sandbox hat, ohne
    # eine zusätzliche Chargebee-Subscription-Abfrage zu brauchen.
    products = company.get('products') or []
    has_existing_sandbox = any(str(p).lower().startswith('sandbox') for p in products)
    return {
        'planhat_id': company.get('_id'),
        'name': company.get('name'),
        'sandbox_raw': sandbox_raw,
        'spiegelung_raw': spiegelung_raw,
        'cs_package': cs_package,
        'hubspot_url': hubspot_url,
        'cb_customer_id': cb_customer_id,
        'has_existing_sandbox': has_existing_sandbox,
        'planhat_url': f"https://ws.planhat.com/xentral/home/content-explorer?profile=Company.{company.get('_id')}",
    }


def get_planhat_sandbox_fields(customer_name: str, api_token: str, debit_number=None) -> dict | None:
    """Sucht den Planhat-Kunden und liefert die Sandbox-Preis-Custom-Fields.

    Bevorzugt den exakten extid-Lookup über die Chargebee-Debitorennummer
    (`debit_number` == Planhat `externalId`) — zuverlässig und schnell.
    Nur wenn keine Debitorennummer vorliegt, wird auf einen vollständigen
    Namens-Scan zurückgegriffen (siehe `_planhat_find_by_name_scan`).

    Gibt None zurück wenn kein Treffer gefunden wurde, oder
    {'ambiguous': True, 'candidates': [...]} bei mehreren Treffern — niemals raten.
    """
    company = None
    if debit_number:
        company = _planhat_find_by_external_id(debit_number, api_token)

    if not company:
        try:
            companies = _planhat_find_by_name_scan(customer_name, api_token)
        except Exception as e:
            logger.warning(f"get_planhat_sandbox_fields({customer_name!r}) failed: {e}")
            return None
        if not companies:
            return None
        if len(companies) > 1:
            return {
                'ambiguous': True,
                'candidates': [c.get('name') for c in companies],
            }
        company = companies[0]

    return _planhat_company_to_result(company)


def get_planhat_sandbox_fields_by_id(planhat_id: str, api_token: str) -> dict | None:
    """Direkter Lookup per Planhat-Firmen-ID (z.B. aus einem gepasteten
    ws.planhat.com/...?profile=Company.{id}-Link) — GET /companies/{id}, keine
    Mehrdeutigkeit möglich."""
    headers = {'Authorization': f'Bearer {api_token}'}
    try:
        resp = requests.get(f'{PLANHAT_BASE_URL}/companies/{planhat_id}', headers=headers, timeout=15)
        if not resp.ok:
            return None
        company = resp.json()
    except Exception as e:
        logger.warning(f"get_planhat_sandbox_fields_by_id({planhat_id!r}) failed: {e}")
        return None
    if not company or not company.get('_id'):
        return None
    return _planhat_company_to_result(company)


# ---------------------------------------------------------------------------
# Preis-/Text-Mapping
# ---------------------------------------------------------------------------

_SANDBOX_PARAGRAPH_MAP = {
    "130€/99€": "kein_neues_servicepaket_oder_standard_sm",
    "free": "growth_s_premium_m",
    "49€": "standard_l",
}
_SPIEGELUNG_PARAGRAPH_MAP = {
    "149€": "kein_servicepaket",
    "299€": "standard_s_l",
    "199€": "growth_s_l",
    "99€": "premium_s_m",
}
_FREE_EQUIVALENT = {"free", "0€", "0", "kostenfrei"}


def resolve_paragraph_variants(
    sandbox_raw: str | None, spiegelung_raw: str | None, cs_package: str | None
) -> dict:
    """Löst die Preis-/Text-Variante für Template 1 (neue Sandbox) auf.

    Reihenfolge (siehe Plan, live gegen Produktionsdaten verifiziert):
    1. Success-Servicepaket-Override (Datenqualitäts-Fix) — geht IMMER vor.
    2. "Beide Felder free-äquivalent" → kombiniertes Premium-L-Sondertemplate.
    3. Ansonsten unabhängige Map-Lookups pro Feld.
    4. Unbekannter Wert in einem der beiden Felder → 'unresolved', niemals raten.
    """
    if cs_package and 'success' in cs_package.lower():
        return {
            'mode': 'standard',
            'sandbox_key': 'kein_neues_servicepaket_oder_standard_sm',
            'spiegelung_key': 'kein_servicepaket',
            'override_reason': 'success_package',
        }

    sandbox_norm = (sandbox_raw or '').strip().lower()
    spiegelung_norm = (spiegelung_raw or '').strip().lower()

    if sandbox_norm in _FREE_EQUIVALENT and spiegelung_norm in _FREE_EQUIVALENT:
        return {'mode': 'combined_premium_l'}

    sandbox_key = _SANDBOX_PARAGRAPH_MAP.get(sandbox_raw or '')
    if sandbox_key is None:
        return {'mode': 'unresolved', 'unresolved_field': 'Sandbox', 'raw_value': sandbox_raw}

    spiegelung_key = _SPIEGELUNG_PARAGRAPH_MAP.get(spiegelung_raw or '')
    if spiegelung_key is None:
        return {'mode': 'unresolved', 'unresolved_field': 'Sandbox Spiegelung', 'raw_value': spiegelung_raw}

    return {'mode': 'standard', 'sandbox_key': sandbox_key, 'spiegelung_key': spiegelung_key}


# Erweiterte Spiegelung-Map nur für Template 2 (Spiegelung auf bereits bestehender Sandbox) —
# ergänzt um den eigenständigen, kostenfreien Premium-L-Bucket. Template 1's Map bleibt
# unverändert (dort wird "beide Felder free" separat über combined_premium_l abgefangen).
_SPIEGELUNG_ONLY_PARAGRAPH_MAP = {
    **_SPIEGELUNG_PARAGRAPH_MAP,
    **{val: "premium_l" for val in _FREE_EQUIVALENT},
}


def resolve_spiegelung_only_variant(spiegelung_raw: str | None, cs_package: str | None) -> dict:
    """Löst die Preis-/Text-Variante für Template 2 (Spiegelung auf bestehender Sandbox) auf.

    Spiegelt resolve_paragraph_variants' Success-Override-Logik, betrachtet aber
    ausschließlich das Sandbox-Spiegelung-Feld.
    """
    if cs_package and 'success' in cs_package.lower():
        return {
            'mode': 'standard',
            'spiegelung_key': 'kein_servicepaket',
            'override_reason': 'success_package',
        }

    spiegelung_norm = (spiegelung_raw or '').strip().lower()
    if spiegelung_norm in _FREE_EQUIVALENT:
        return {'mode': 'standard', 'spiegelung_key': 'premium_l'}

    spiegelung_key = _SPIEGELUNG_ONLY_PARAGRAPH_MAP.get(spiegelung_raw or '')
    if spiegelung_key is None:
        return {'mode': 'unresolved', 'unresolved_field': 'Sandbox Spiegelung', 'raw_value': spiegelung_raw}

    return {'mode': 'standard', 'spiegelung_key': spiegelung_key}


# ---------------------------------------------------------------------------
# E-Mail-Templates — wortgleich aus Saras Vorlage übernommen, NICHT umformulieren.
# ---------------------------------------------------------------------------

_SANDBOX_PARAGRAPHS = {
    "kein_neues_servicepaket_oder_standard_sm": (
        "Die Sandbox kostet im Monatsvertrag 130€ im Monat, im Jahresvertrag 99€ im Monat. "
        "Monatsverträge sind mit einer Frist von 30 Tagen zum Ende der monatlichen Laufzeit "
        "kündbar, Jahresverträge mit einer Frist von 3 Monaten zum Ende der jährlichen "
        "Laufzeit (siehe Punkt 13 unserer AGB)."
    ),
    "standard_l": (
        "Im Rahmen eures Standard L-Servicepakets erhaltet ihr die Sandbox zum reduzierten "
        "Preis von 49€ pro Monat. Sie ist mit einer Frist von 30 Tagen zum Ende der "
        "monatlichen Laufzeit kündbar (siehe Punkt 13 unserer AGB)."
    ),
    "growth_s_premium_m": (
        "Im Rahmen eures Servicepakets stellen wir euch die Sandbox kostenfrei zur Verfügung."
    ),
}

_SPIEGELUNG_PARAGRAPHS = {
    "kein_servicepaket": "Die optionale einmalige Spiegelung der Daten kostet 149€.",
    "standard_s_l": "Die optionale einmalige Spiegelung kostet 299€.",
    "growth_s_l": "Die optionale einmalige Spiegelung der Daten kostet 199€.",
    "premium_s_m": "Die optionale einmalige Spiegelung der Daten kostet 99€.",
    "premium_l": "Im Rahmen deines Premium L Service-Pakets ist die Spiegelung für dich kostenfrei.",
}

_BASE_TEMPLATE = """{GREETING}

danke für deine Nachricht! Gerne richten wir dir eine Sandbox ein. Diese wird standardmäßig leer bereitgestellt, auf Wunsch können wir aber gerne die Daten aus deiner Hauptinstanz auf die Sandbox spiegeln.

{SANDBOX_PARAGRAPH}

{SPIEGELUNG_PARAGRAPH}

Bitte beachte, dass der initiale Versand der Sandbox-Zugangsdaten aus technischen Gründen nur an die E-Mail-Adresse des vertraglichen Entscheidungsträgers möglich ist, in eurem Fall also an {DECIDER_EMAIL}. Natürlich könnt ihr nach Erhalt aber beliebige weitere Nutzer hinzufügen.

Bitte bestätige mir kurz, dass du damit einverstanden bist und ob du eine Spiegelung der Daten wünschst. Wenn ihr eine Spiegelung wollt, teile uns bitte auch mit, ob euer Custom Code (falls vorhanden) ebenfalls übertragen werden soll. Falls dir ein bestimmter Zeitpunkt für die Umsetzung lieber ist, lass es uns wissen — andernfalls gebe ich die Erstellung der Sandbox direkt nach deiner Bestätigung in Auftrag."""

_COMBINED_PREMIUM_L_TEMPLATE = """{GREETING}

danke für deine Nachricht! Gerne richten wir dir eine Sandbox ein. Diese wird standardmäßig leer bereitgestellt, auf Wunsch können wir aber gerne die Daten aus deiner Hauptinstanz auf die Sandbox spiegeln.

Im Rahmen eures Premium L-Servicepakets ist sowohl die Bereitstellung der Sandbox als auch die optionale einmalige Spiegelung der Daten für euch kostenfrei.

Bitte beachtet, dass der initiale Versand der Sandbox-Zugangsdaten nur an die E-Mail-Adresse des vertraglichen Entscheidungsträgers möglich ist, in eurem Fall also an {DECIDER_EMAIL}. Natürlich könnt ihr nach Erhalt aber beliebige weitere Nutzer hinzufügen.

Bitte bestätige mir kurz, ob du eine Spiegelung der Daten wünschst. Wenn ja, teile mir bitte auch mit, ob euer Custom Code (falls vorhanden) dabei ebenfalls übertragen werden soll. Falls dir ein bestimmter Zeitpunkt für die Umsetzung lieber ist, lass es uns wissen — andernfalls gebe ich die Erstellung der Sandbox direkt nach deiner Bestätigung in Auftrag.

Gib mir gerne Bescheid, wenn Du weitere Infos brauchst."""

_EXISTING_SANDBOX_MIRRORING_TEMPLATE = """{GREETING}

danke für deine Nachricht! Gerne spiegeln wir die Daten aus deiner Hauptinstanz auf deine Sandbox.

{SPIEGELUNG_PARAGRAPH}

Bitte beachte, dass bei der Spiegelung alle Daten und Einstellungen aus der Hauptinstanz übernommen werden. Das bedeutet, dass die bestehenden Daten und Einstellungen der Sandbox gelöscht beziehungsweise überschrieben werden.

Zudem sind nach der Spiegelung alle Prozessstarter in der Sandbox standardmäßig deaktiviert und müssen zum Testen gegebenenfalls wieder aktiviert werden.

Bitte bestätige mir kurz, ob du damit einverstanden bist, bevor ich unsere Entwickler mit der Spiegelung beauftrage. Wenn ihr Custom Code nutzt, teile uns bitte auch mit, ob dieser ebenfalls in die Sandbox übertragen werden soll. Falls dir ein bestimmter Zeitpunkt für die Spiegelung lieber ist, lass es uns wissen — andernfalls beauftragen wir sie direkt nach deiner Bestätigung."""


def _greeting(first_name: str | None) -> str:
    """Anrede-Regel: immer nur Vorname ('Hallo Tamara,'), sonst Fallback ohne Namen ('Hallo,')."""
    return f"Hallo {first_name}," if first_name else "Hallo,"


def build_customer_email(first_name: str | None, decider_email: str, variant: dict) -> str:
    """Baut den fertigen Kunden-E-Mail-Text für die Neu-Sandbox-Anfrage (Template 1).

    variant['mode'] muss 'standard' oder 'combined_premium_l' sein — 'unresolved'
    darf hier nie ankommen (der Aufrufer muss stattdessen eine Rückfrage stellen).
    """
    greeting = _greeting(first_name)
    if variant['mode'] == 'combined_premium_l':
        return _COMBINED_PREMIUM_L_TEMPLATE.format(GREETING=greeting, DECIDER_EMAIL=decider_email)
    if variant['mode'] == 'standard':
        sandbox_paragraph = _SANDBOX_PARAGRAPHS[variant['sandbox_key']]
        spiegelung_paragraph = _SPIEGELUNG_PARAGRAPHS[variant['spiegelung_key']]
        return _BASE_TEMPLATE.format(
            GREETING=greeting,
            SANDBOX_PARAGRAPH=sandbox_paragraph,
            SPIEGELUNG_PARAGRAPH=spiegelung_paragraph,
            DECIDER_EMAIL=decider_email,
        )
    raise ValueError(f"build_customer_email: unerwarteter variant['mode']={variant.get('mode')!r}")


def build_existing_sandbox_mirroring_email(first_name: str | None, decider_email: str, spiegelung_key: str) -> str:
    """Baut den fertigen Kunden-E-Mail-Text für Template 2 (Spiegelung auf bestehender Sandbox).

    decider_email wird hier bewusst NICHT in den Text eingesetzt (keine neuen
    Zugangsdaten bei diesem Szenario) — Parameter bleibt aus Konsistenzgründen
    mit der übrigen Aufruf-Konvention (z.B. für künftiges Logging/Audit) erhalten.
    """
    greeting = _greeting(first_name)
    spiegelung_paragraph = _SPIEGELUNG_PARAGRAPHS[spiegelung_key]
    return _EXISTING_SANDBOX_MIRRORING_TEMPLATE.format(
        GREETING=greeting,
        SPIEGELUNG_PARAGRAPH=spiegelung_paragraph,
    )


# ---------------------------------------------------------------------------
# Slack Block Kit Builder
# ---------------------------------------------------------------------------

_VARIANT_EXPLANATIONS = {
    "kein_neues_servicepaket_oder_standard_sm": "Planhat-Feld `Sandbox` = '130€/99€' → kein neues Servicepaket / Standard S–M",
    "standard_l": "Planhat-Feld `Sandbox` = '49€' → Standard L",
    "growth_s_premium_m": "Planhat-Feld `Sandbox` = 'free' → Growth S – Premium M",
}
_SPIEGELUNG_EXPLANATIONS = {
    "kein_servicepaket": "Planhat-Feld `Sandbox Spiegelung` = '149€' → kein Servicepaket",
    "standard_s_l": "Planhat-Feld `Sandbox Spiegelung` = '299€' → Standard S–L",
    "growth_s_l": "Planhat-Feld `Sandbox Spiegelung` = '199€' → Growth S–L",
    "premium_s_m": "Planhat-Feld `Sandbox Spiegelung` = '99€' → Premium S–M",
    "premium_l": "Planhat-Feld `Sandbox Spiegelung` = 'free'/'kostenfrei' → Premium L (kostenfrei)",
}


def _fit_confirmation_buttons_block(with_package: bool = False) -> dict:
    """Buttons als Alternative zum Freitext-Weg ('ja'/Korrekturtext) bei der
    E-Mail-Entwurfs-Bestätigung — beide Wege funktionieren nebeneinander.
    `with_package`: dritter Button „Anderes Success-Paket“ (nur bei neuer Sandbox)."""
    elements = [
        {
            'type': 'button',
            'text': {'type': 'plain_text', 'text': '✅ Passt'},
            'action_id': 'sandbox_fit_confirmed',
            'value': 'confirmed',
            'style': 'primary',
        },
        {
            'type': 'button',
            'text': {'type': 'plain_text', 'text': '✏️ Korrektur nötig'},
            'action_id': 'sandbox_fit_correction',
            'value': 'correction',
        },
    ]
    if with_package:
        elements.append({
            'type': 'button',
            'text': {'type': 'plain_text', 'text': '🔄 Anderes Success-Paket'},
            'action_id': 'sandbox_fit_other_package',
            'value': 'other_package',
        })
    return {'type': 'actions', 'elements': elements}


# Preiskategorien für „Anderes Success-Paket“: bestimmen E-Mail-Absatz und später das Video.
SANDBOX_PACKAGE_CHOICES = {
    'free': ('Kostenlos', 'growth_s_premium_m'),
    'standard_l': ('Standard L', 'standard_l'),
    'paid': ('Monatsvertrag 130 € / Jahresvertrag 99 €', 'kein_neues_servicepaket_oder_standard_sm'),
}


def build_sandbox_package_choice_blocks() -> list[dict]:
    return [
        {'type': 'section', 'text': {'type': 'mrkdwn',
         'text': "Welche Preiskategorie gilt für die Sandbox? Ich schreibe den E-Mail-Entwurf dann neu."}},
        {'type': 'actions', 'elements': [
            {'type': 'button', 'action_id': f'sandbox_pkg_{k}', 'value': k,
             'text': {'type': 'plain_text', 'text': label}}
            for k, (label, _) in SANDBOX_PACKAGE_CHOICES.items()]},
    ]


def build_sandbox_created_pause_blocks() -> list[dict]:
    """Pause zwischen Sandbox-Anlage und Spiegelung: Für die Spiegelung muss die Sandbox existieren."""
    return [
        {'type': 'section', 'text': {'type': 'mrkdwn', 'text': (
            ":hourglass_flowing_sand: Leg jetzt bitte die Sandbox an. Sobald sie erstellt ist (die Instanz-URL "
            "steht dann in Chargebee in den Custom Fields der Sandbox-Subscription), klick auf den Button. "
            "Danach frage ich nach der Spiegelung.")}},
        {'type': 'actions', 'elements': [
            {'type': 'button', 'style': 'primary', 'action_id': 'sandbox_created', 'value': 'created',
             'text': {'type': 'plain_text', 'text': '✅ Sandbox ist erstellt'}}]},
    ]


def build_mirror_done_customer_email(first_name: str | None, sandbox_url: str | None) -> str:
    """E-Mail an den Kunden nach abgeschlossener Spiegelung (zum Rauskopieren)."""
    url = sandbox_url or '‹Sandbox-URL›'
    return (
        f"{_greeting(first_name)}\n\n"
        "die Spiegelung eurer Daten aus der Hauptinstanz in eure Sandbox ist abgeschlossen. "
        f"Unter {url} findet ihr ab sofort den aktuellen Datenstand eurer Hauptinstanz.\n\n"
        "Änderungen, die ihr in der Sandbox vornehmt, wirken sich nicht auf eure Hauptinstanz aus. "
        "Ihr könnt dort also in Ruhe testen.\n\n"
        "Wenn ihr Fragen habt, meldet euch gerne."
    )


def build_sandbox_ready_customer_email(first_name: str | None, decider_email: str | None,
                                      sandbox_url: str | None) -> str:
    """E-Mail an den Kunden, sobald die Sandbox erstellt ist (zum Rauskopieren, Feedback Daniel Löffler)."""
    url = sandbox_url or '‹Sandbox-URL›'
    email = decider_email or '‹E-Mail des Entscheidungsträgers›'
    return (
        f"{_greeting(first_name)}\n\n"
        f"eure Sandbox ist eingerichtet und unter {url} erreichbar.\n\n"
        f"Den Link zum Festlegen eures Passworts schicken wir an {email}. Bitte nutzt ihn zeitnah, "
        "da er nur begrenzt gültig ist. Falls keine E-Mail ankommt oder der Link abgelaufen ist, meldet euch "
        "einfach kurz, dann senden wir ihn erneut.\n\n"
        "Weitere Nutzer könnt ihr nach dem ersten Login jederzeit selbst in der Sandbox hinzufügen.\n\n"
        "Wenn ihr Fragen habt, meldet euch gerne."
    )


def _hubspot_reminder_line(planhat_result: dict, decider_email: str | None = None) -> str:
    """Hinweis an den CSM, den Chargebee-Kontakt auch in HubSpot zu prüfen, mit konkretem Prüfweg
    (Feedback Daniel Löffler): Die Login-Mail für die Sandbox geht an den HubSpot-Kontakt mit genau
    dieser E-Mail-Adresse. Link auf HubSpot, falls Planhats `custom.Hubspot`-Feld vorhanden ist."""
    hubspot_url = planhat_result.get('hubspot_url')
    hubspot = f"<{hubspot_url}|HubSpot>" if hubspot_url else "HubSpot"
    email = f"`{decider_email}`" if decider_email else "der Chargebee-Kontakt-E-Mail"
    return (
        f"💡 *HubSpot prüfen:* In {hubspot} beim Unternehmen unter *Kontakte* muss ein Kontakt mit genau "
        f"{email} hinterlegt und mit dem Unternehmen verknüpft sein, denn an diese Adresse (Feld „Email ID“ der "
        "Chargebee-Subscription) geht die Login-Mail. Fehlt er oder ist die Adresse anders geschrieben: vor der "
        "Sandbox-Anlage anlegen bzw. korrigieren. Kommt keine Login-Mail an oder ist der Link abgelaufen: Kontakt "
        "in HubSpot öffnen und den Set-Password-Link manuell senden (Meldungen dazu in #hs-loginmail-notification)."
    )


def build_sandbox_lookup_result_blocks(
    customer_name: str, chargebee_result: dict, planhat_result: dict, variant: dict, email_text: str
) -> list[dict]:
    """Recap der Lookups + fertiger E-Mail-Entwurf zum 1:1-Kopieren."""
    lines = [f"*Kunde:* {customer_name}"]
    if chargebee_result.get('email'):
        lines.append(f"*Chargebee-Kontakt (Decider):* {chargebee_result['email']}")
    if planhat_result.get('planhat_url'):
        lines.append(f"*Planhat:* <{planhat_result['planhat_url']}|{planhat_result.get('name', customer_name)}>")
    lines.append(_hubspot_reminder_line(planhat_result, chargebee_result.get('email')))

    if variant.get('override_reason') == 'success_package':
        lines.append(":warning: Servicepaket enthält 'Success' → Basis-Variante erzwungen (Datenqualitäts-Fix)")
    elif variant.get('mode') == 'combined_premium_l':
        lines.append("*Preis-Variante:* Beide Felder free-äquivalent → kombiniertes Premium-L-Sondertemplate")
    else:
        sandbox_key = variant.get('sandbox_key')
        spiegelung_key = variant.get('spiegelung_key')
        if sandbox_key in _VARIANT_EXPLANATIONS:
            lines.append(f"*Preis-Variante Sandbox:* {_VARIANT_EXPLANATIONS[sandbox_key]}")
        if spiegelung_key in _SPIEGELUNG_EXPLANATIONS:
            lines.append(f"*Preis-Variante Spiegelung:* {_SPIEGELUNG_EXPLANATIONS[spiegelung_key]}")

    text = '\n'.join(lines)
    text += f"\n\n```\n{email_text}\n```"
    text += "\n\nPasst das so? Antworte mit *ja* oder beschreibe kurz, was nicht passt — oder nutze die Buttons:"
    return [
        {'type': 'section', 'text': {'type': 'mrkdwn', 'text': text}},
        _fit_confirmation_buttons_block(with_package=True),
    ]


def build_existing_sandbox_result_blocks(
    customer_name: str, chargebee_result: dict, planhat_result: dict, variant: dict, email_text: str
) -> list[dict]:
    """Recap + E-Mail-Entwurf für den Fall, dass der Kunde laut Planhat bereits eine
    Sandbox hat — nutzt Template 2 (Spiegelung auf bestehender Sandbox) statt Template 1."""
    lines = [f"*Kunde:* {customer_name}"]
    lines.append(
        ":bulb: Kunde hat laut Planhat bereits eine Sandbox (aktives Produkt beginnt mit "
        "`sandbox`) → Spiegelungs-Template statt Neu-Sandbox-Vorlage vorgeschlagen."
    )
    if chargebee_result.get('email'):
        lines.append(f"*Chargebee-Kontakt (Decider):* {chargebee_result['email']}")
    if planhat_result.get('planhat_url'):
        lines.append(f"*Planhat:* <{planhat_result['planhat_url']}|{planhat_result.get('name', customer_name)}>")
    lines.append(_hubspot_reminder_line(planhat_result, chargebee_result.get('email')))

    if variant.get('override_reason') == 'success_package':
        lines.append(":warning: Servicepaket enthält 'Success' → Basis-Variante erzwungen (Datenqualitäts-Fix)")
    else:
        spiegelung_key = variant.get('spiegelung_key')
        if spiegelung_key in _SPIEGELUNG_EXPLANATIONS:
            lines.append(f"*Preis-Variante Spiegelung:* {_SPIEGELUNG_EXPLANATIONS[spiegelung_key]}")

    text = '\n'.join(lines)
    text += f"\n\n```\n{email_text}\n```"
    text += "\n\nPasst das so? Antworte mit *ja* oder beschreibe kurz, was nicht passt — oder nutze die Buttons:"
    return [
        {'type': 'section', 'text': {'type': 'mrkdwn', 'text': text}},
        _fit_confirmation_buttons_block(),
    ]


def build_sandbox_clarification_blocks(reason: str) -> list[dict]:
    """Rückfrage bei Mehrdeutigkeit/keinem Match/unbekanntem Feldwert — niemals raten."""
    return [{'type': 'section', 'text': {'type': 'mrkdwn', 'text': f":thinking_face: {reason}"}}]


def build_sandbox_come_back_later_blocks() -> list[dict]:
    """Bestätigt den Entwurf und bittet den CSM, nach Kundenantwort in den Thread zurückzukommen.

    Bietet zusätzlich zur Text-Antwort einen Button ('Kunde hat sich zurückgemeldet'),
    der direkt zur Scope-Frage springt — bequemer als selbst etwas tippen zu müssen.
    Beide Wege funktionieren nebeneinander (siehe _advance_sandbox_thread für den
    Text-Weg, sandbox_customer_replied-Action-Handler für den Button-Weg).
    """
    text = (
        "Perfekt! Schick die E-Mail an den Kunden. Sobald du eine Antwort hast, "
        "schreib einfach hier im Thread weiter oder klick unten — "
        "ich frage dich dann nach den nächsten Schritten."
    )
    return [
        {'type': 'section', 'text': {'type': 'mrkdwn', 'text': text}},
        {
            'type': 'actions',
            'elements': [
                {
                    'type': 'button',
                    'text': {'type': 'plain_text', 'text': 'Kunde hat sich zurückgemeldet'},
                    'action_id': 'sandbox_customer_replied',
                    'value': 'customer_replied',
                    'style': 'primary',
                },
            ],
        },
    ]


def build_sandbox_mirroring_question_blocks(has_existing_sandbox: bool) -> list[dict]:
    """Fragt per Ja/Nein-Buttons, ob der Kunde eine Spiegelung möchte.

    Ersetzt die frühere 3-Wege-Frage (neue Sandbox / +Spiegelung / Spiegelung auf
    bestehender Sandbox) — ob es um eine neue oder eine bereits bestehende Sandbox
    geht, ist durch `has_existing_sandbox` (aus Schritt 1, Planhat-Lookup) schon
    bekannt, das muss der CSM nicht mehr separat auswählen. Der Handler
    (`_handle_sandbox_mirroring_choice` in bot.py) leitet aus dieser Info +
    Ja/Nein den finalen Scope ab.
    """
    if has_existing_sandbox:
        prompt = "Möchte der Kunde die Spiegelung auf die bestehende Sandbox durchführen lassen?"
    else:
        prompt = "Möchte der Kunde zusätzlich zur neuen Sandbox auch eine Spiegelung?"
    return [
        {'type': 'section', 'text': {'type': 'mrkdwn', 'text': prompt}},
        {
            'type': 'actions',
            'elements': [
                {
                    'type': 'button',
                    'text': {'type': 'plain_text', 'text': 'Ja'},
                    'action_id': 'sandbox_wants_mirroring_yes',
                    'value': 'yes',
                    'style': 'primary',
                },
                {
                    'type': 'button',
                    'text': {'type': 'plain_text', 'text': 'Nein'},
                    'action_id': 'sandbox_wants_mirroring_no',
                    'value': 'no',
                },
            ],
        },
    ]


# Loom-Anleitungen zur Sandbox-Erstellung in Chargebee, von Sara bereitgestellt.
# Welches Video passt, richtet sich nach der bereits in Schritt 1 berechneten
# Sandbox-Preis-Variante ("kostenlos" deckt sich 1:1 mit dem dort erkannten
# free/kombinierten-Premium-L-Fall) bzw. — falls nicht kostenlos — danach, ob der
# Kunde in seiner Antwort einen Monats- oder Jahresvertrag für die Sandbox gewählt
# hat (das weiß nur der CSM, dafür gibt es die Rückfrage unten).
# Stand 07.10.2026 (neu aufgenommen). Standard L hat eine eigene Variante zum reduzierten Preis,
# dort entfällt die Rückfrage Monats-/Jahresvertrag.
LOOM_SANDBOX_FREE_URL = "https://www.loom.com/share/937db068a30b40888f66c812adc0bd52"
LOOM_SANDBOX_MONTHLY_URL = "https://www.loom.com/share/332200b3b0f24373bed3ba6565e16f19"
LOOM_SANDBOX_ANNUAL_URL = "https://www.loom.com/share/0ff1310e02e547bf92585e632cf4e380"
LOOM_SANDBOX_STANDARD_L_URL = "https://www.loom.com/share/06a70c07bfec47958796cacc7cf47f59"


def sandbox_is_standard_l(variant: dict) -> bool:
    """True, wenn Schritt 1 die Standard-L-Variante erkannt hat (Planhat-Feld `Sandbox` = '49€')."""
    return variant.get('mode') == 'standard' and variant.get('sandbox_key') == 'standard_l'


def sandbox_is_free(variant: dict) -> bool:
    """True für exakt die Fälle, die Schritt 1 schon als kostenfrei erkannt hat
    (Growth S–Premium M sowie das kombinierte Premium-L-Sondertemplate)."""
    if variant.get('mode') == 'combined_premium_l':
        return True
    if variant.get('mode') == 'standard' and variant.get('sandbox_key') == 'growth_s_premium_m':
        return True
    return False


def sandbox_scope_needs_billing(scope: str, variant: dict) -> bool:
    """True wenn im aufgelösten Szenario tatsächlich etwas zu berechnen ist —
    steuert, ob CS Admin überhaupt benachrichtigt wird (kostenfreie Fälle brauchen
    keine Rechnung, also auch keine Benachrichtigung)."""
    if scope == 'mirror_existing':
        return variant.get('spiegelung_key') != 'premium_l'
    if variant.get('mode') == 'combined_premium_l':
        return False
    if scope == 'new_only':
        return variant.get('sandbox_key') != 'growth_s_premium_m'
    # new_plus_mirror: combined_premium_l (beides kostenfrei) bereits oben ausgeschlossen —
    # jede andere Kombination hat mindestens beim Sandbox- oder Spiegelung-Anteil Kosten.
    return True


# Kommunizierte Preise je Variante (identisch zu den Texten in _SANDBOX_PARAGRAPHS /
# _SPIEGELUNG_PARAGRAPHS), damit CS Admin die Rechnung ohne Nachschlagen stellen kann.
_SANDBOX_COST = {
    'kein_neues_servicepaket_oder_standard_sm': {'monthly': '130 €/Monat (Monatsvertrag)',
                                                  'annual': '99 €/Monat (Jahresvertrag)'},
    'standard_l': {'monthly': '49 €/Monat (Standard L)'},
    'growth_s_premium_m': {'monthly': 'kostenfrei'},
}
_SPIEGELUNG_COST = {
    'kein_servicepaket': 'einmalig 149 €',
    'standard_s_l': 'einmalig 299 €',
    'growth_s_l': 'einmalig 199 €',
    'premium_s_m': 'einmalig 99 €',
    'premium_l': 'kostenfrei',
}


def sandbox_billing_cost_line(scope: str, variant: dict, contract_type: str | None = None) -> str:
    """Kurzzeile mit den dem Kunden kommunizierten Kosten für den Rechnungs-Post,
    z.B. "Sandbox 130 €/Monat (Monatsvertrag) · Spiegelung einmalig 199 €".
    Leer, wenn die Variante unbekannt ist (dann lieber nichts als etwas Falsches)."""
    variant = variant or {}
    parts = []
    if scope in ('new_only', 'new_plus_mirror'):
        if variant.get('mode') == 'combined_premium_l':
            parts.append('Sandbox kostenfrei')
        else:
            prices = _SANDBOX_COST.get(variant.get('sandbox_key') or '')
            if prices:
                if contract_type in prices:
                    parts.append(f"Sandbox {prices[contract_type]}")
                else:
                    parts.append('Sandbox ' + ' bzw. '.join(prices.values()))
    if scope in ('new_plus_mirror', 'mirror_existing'):
        if variant.get('mode') == 'combined_premium_l':
            parts.append('Spiegelung kostenfrei')
        else:
            cost = _SPIEGELUNG_COST.get(variant.get('spiegelung_key') or '')
            if cost:
                parts.append(f"Spiegelung {cost}")
    return ' · '.join(parts)


def chargebee_customer_url(customer_id: str | None) -> str:
    return f"https://{CHARGEBEE_SITE}.chargebee.com/d/customers/{customer_id}" if customer_id else ''


_SCOPE_LABELS = {
    'new_only': 'Nur neue Sandbox anlegen',
    'new_plus_mirror': 'Neue Sandbox anlegen + Spiegelung',
    'mirror_existing': 'Spiegelung auf bestehender Sandbox',
}


def build_sandbox_admin_billing_blocks(
    customer_name: str, scope: str, requester_name: str, origin_permalink: str | None = None,
    chargebee_customer_id: str | None = None, cost_line: str = '',
) -> list[dict]:
    """CS-Admin-Benachrichtigung: eine (neue oder gespiegelte) Sandbox wird
    umgesetzt und muss berechnet werden. `origin_permalink` wird nur beim
    Cross-Posting aus einem anderen Channel/DM mitgegeben, damit CS Admin den
    vollen Kontext im Ursprungs-Thread findet."""
    if scope == 'new_only':
        # Nur neue Sandbox: reine Info für CS Admin, kein To-do (der Bot setzt direkt ✅).
        lines = [
            f":information_source: *FYI: Neue Sandbox wird angelegt* — {customer_name}",
            f"*Angefragt von:* {requester_name}",
        ]
        if origin_permalink:
            lines.append(f"*Ursprungs-Thread:* {origin_permalink}")
        return [{'type': 'section', 'text': {'type': 'mrkdwn', 'text': '\n'.join(lines)}}]
    admin_mentions = ' '.join(f'<@{uid}>' for uid in CS_ADMIN_USER_IDS)
    lines = [
        f"💰 {admin_mentions} *Sandbox-Rechnungsstellung nötig* — {customer_name}",
        f"*Szenario:* {_SCOPE_LABELS.get(scope, scope)}",
        f"*Angefragt von:* {requester_name}",
    ]
    if cost_line:
        lines.append(f"*Kommunizierte Kosten:* {cost_line}")
    if chargebee_customer_id:
        lines.append(f"*Chargebee:* {chargebee_customer_url(chargebee_customer_id)}")
    if origin_permalink:
        lines.append(f"*Ursprungs-Thread:* {origin_permalink}")
    text = '\n'.join(lines)
    return [
        {'type': 'section', 'text': {'type': 'mrkdwn', 'text': text}},
        {
            'type': 'actions',
            'elements': [
                {
                    'type': 'button',
                    'text': {'type': 'plain_text', 'text': 'Für Rechnungsstellung übernehmen'},
                    'action_id': 'sandbox_admin_take_billing',
                    'value': json.dumps({'n': customer_name, 'scope': scope}, ensure_ascii=False),
                },
            ],
        },
    ]


def build_sandbox_contract_type_question_blocks() -> list[dict]:
    """Fragt per Buttons, ob der Kunde einen Monats- oder Jahresvertrag für die
    Sandbox gewählt hat — bestimmt, welches Loom-Video zur Chargebee-Erstellung passt."""
    return [
        {
            'type': 'section',
            'text': {
                'type': 'mrkdwn',
                'text': 'Hat der Kunde einen Monats- oder Jahresvertrag für die Sandbox gewählt?',
            },
        },
        {
            'type': 'actions',
            'elements': [
                {
                    'type': 'button',
                    'text': {'type': 'plain_text', 'text': 'Monatsvertrag'},
                    'action_id': 'sandbox_contract_monthly',
                    'value': 'monthly',
                },
                {
                    'type': 'button',
                    'text': {'type': 'plain_text', 'text': 'Jahresvertrag'},
                    'action_id': 'sandbox_contract_annual',
                    'value': 'annual',
                },
            ],
        },
    ]


def build_sandbox_video_blocks(loom_url: str) -> list[dict]:
    """Verlinkt die passende Loom-Anleitung zur Sandbox-Erstellung in Chargebee."""
    return [{
        'type': 'section',
        'text': {'type': 'mrkdwn', 'text': f"🎥 Anleitung zur Sandbox-Erstellung in Chargebee: {loom_url}"},
    }]


def build_sandbox_step2_stub_blocks(scope: str) -> list[dict]:
    """Platzhalter für Schritt 2 (Chargebee-Umsetzung).

    TODO: replace with real, detailed guidance (+ screenshots) once Sara provides the content.
    """
    # Neue Zugangsdaten werden nur verschickt, wenn tatsächlich eine neue Sandbox
    # entsteht — bei mirror_existing sendet Template 2 laut Text explizit keine
    # neuen Zugangsdaten, daher der Login-Mail-Hinweis nur für diese beiden Fälle.
    _login_mail_hint = (
        "\n\n📬 Behalte außerdem den Channel #hs-loginmail-notification im Auge, "
        "um sicherzugehen, dass der Kunde seine Login-Daten erhalten hat."
    )
    if scope == 'new_only':
        text = (
            "Als nächstes: Sandbox-Item in Chargebee hinzufügen (Namenskonvention `sandbox-*`, "
            "z.B. `sandbox-monthly-contract-monthly-payment`). Eine ausführliche Anleitung mit "
            "Screenshots folgt hier bald." + _login_mail_hint
        )
    elif scope == 'new_plus_mirror':
        text = (
            "Als nächstes: Sandbox-Item in Chargebee hinzufügen (Namenskonvention `sandbox-*`, "
            "z.B. `sandbox-monthly-contract-monthly-payment`). Eine ausführliche Anleitung mit "
            "Screenshots folgt hier bald.\n\n"
            "Zusätzlich wird für die Spiegelung ein Jira-Ticket angelegt, sobald die Instanz-Infos "
            "vorliegen (siehe nächste Nachricht)." + _login_mail_hint
        )
    elif scope == 'mirror_existing':
        text = (
            "Als nächstes: Spiegelung auf der bestehenden Sandbox-Subscription in Chargebee "
            "vermerken. Eine ausführliche Anleitung mit Screenshots folgt hier bald.\n\n"
            "Zusätzlich wird für die Spiegelung ein Jira-Ticket angelegt, sobald die Instanz-Infos "
            "vorliegen (siehe nächste Nachricht)."
        )
    else:
        text = "Unbekanntes Szenario — bitte manuell in Chargebee prüfen."
    return [{'type': 'section', 'text': {'type': 'mrkdwn', 'text': text}}]


# ---------------------------------------------------------------------------
# Instanz-Info-Parsing (Prod/Sandbox URL + Serial, vom CSM per Freitext erfragt)
# ---------------------------------------------------------------------------

_INSTANCE_INFO_PATTERNS = {
    'prod_url': r'prod[\s\-_]*url\s*[:\-]\s*(\S+)',
    'prod_serial': r'prod[\s\-_]*serial\s*[:\-]\s*(\S+)',
    'sandbox_url': r'sandbox[\s\-_]*url\s*[:\-]\s*(\S+)',
    'sandbox_serial': r'sandbox[\s\-_]*serial\s*[:\-]\s*(\S+)',
}


def parse_instance_info(text: str) -> dict:
    """Parst die 4 gelabelten Instanz-Info-Zeilen aus einer CSM-Antwort.

    Toleriert kleinere Formatierungsabweichungen (Bindestrich/Unterstrich im Label,
    ':' oder '-' als Trenner, zusätzliche Leerzeichen, Groß-/Kleinschreibung) — mehr
    braucht es nicht, da der CSM lediglich das vorgegebene Format grob nachtippt.
    Gibt nur die tatsächlich gefundenen Keys zurück (fehlende Keys sind schlicht
    nicht im Dict enthalten, nicht None).
    """
    result = {}
    for key, pattern in _INSTANCE_INFO_PATTERNS.items():
        match = re.search(pattern, text or '', re.IGNORECASE)
        if match:
            result[key] = match.group(1)
    return result


def build_sandbox_instance_info_request_blocks(prefill: dict | None = None) -> list[dict]:
    """Fragt den CSM nach den Instanz-Werten, bevor das Jira-Ticket angelegt wird.

    Mit `prefill` (Werte aus dem Instance Manager, siehe fetch_instance_info_from_csm)
    werden die bereits bekannten Werte angezeigt und nur die fehlenden abgefragt.
    """
    prefill = prefill or {}
    labels = {
        'prod_url': 'Prod URL', 'prod_serial': 'Prod Serial',
        'sandbox_url': 'Sandbox URL', 'sandbox_serial': 'Sandbox Serial',
    }
    known = [f"{labels[k]}: {prefill[k]}" for k in labels if prefill.get(k)]
    missing = [f"{labels[k]}: ..." for k in labels if not prefill.get(k)]
    if known:
        text = (
            "Bevor ich das Jira-Ticket für die Spiegelung anlege, fehlen mir noch Instanz-Infos.\n\n"
            "*Aus dem Instance Manager:*\n" + "\n".join(known) + "\n\n"
            "*Bitte ergänzen* (Format beibehalten):\n" + "\n".join(missing)
        )
    else:
        text = (
            "Bevor ich das Jira-Ticket für die Spiegelung anlege, brauche ich noch die "
            "Instanz-Infos. Bitte antworte mit allen vier Zeilen (Format beibehalten):\n\n"
            + "\n".join(missing)
        )
    return [{'type': 'section', 'text': {'type': 'mrkdwn', 'text': text}}]


# ---------------------------------------------------------------------------
# Instanz-Infos aus dem Instance Manager (über den CSM-MCP-Server, read-only)
# ---------------------------------------------------------------------------

CSM_MCP_URL = os.environ.get('CSM_MCP_URL', 'https://csm-mcp.xentral.com/mcp')
CSM_MCP_TOKEN = os.environ.get('CSM_MCP_TOKEN', '')


def _mcp_parse(resp) -> dict | None:
    """Antwort des Streamable-HTTP-MCP lesen: JSON oder Server-Sent-Events (`data: {...}`)."""
    if 'event-stream' in resp.headers.get('content-type', ''):
        for line in resp.text.splitlines():
            if line.startswith('data:'):
                return json.loads(line[5:])
        return None
    return resp.json() if resp.text else None


def csm_customer_lookup(query: str, limit: int = 2) -> list[dict]:
    """Ruft `customer_lookup` des CSM-MCP-Servers auf und liefert die Trefferliste (read-only).

    Leere Liste ohne Token, bei Fehlern oder ohne Treffer."""
    if not (CSM_MCP_TOKEN and query):
        return []
    headers = {
        'Authorization': f'Bearer {CSM_MCP_TOKEN}',
        'Accept': 'application/json, text/event-stream',
        'Content-Type': 'application/json',
    }
    try:
        with requests.Session() as session:
            init = session.post(CSM_MCP_URL, headers=headers, timeout=30, json={
                'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                'params': {'protocolVersion': '2025-03-26', 'capabilities': {},
                           'clientInfo': {'name': 'cs-admin-bot', 'version': '1.0'}},
            })
            init.raise_for_status()
            if init.headers.get('mcp-session-id'):
                headers['Mcp-Session-Id'] = init.headers['mcp-session-id']
            session.post(CSM_MCP_URL, headers=headers, timeout=30,
                         json={'jsonrpc': '2.0', 'method': 'notifications/initialized'})
            resp = session.post(CSM_MCP_URL, headers=headers, timeout=60, json={
                'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                'params': {'name': 'customer_lookup', 'arguments': {'query': str(query), 'limit': limit}},
            })
            resp.raise_for_status()
            payload = _mcp_parse(resp) or {}
        content = (payload.get('result') or {}).get('content') or []
        data = json.loads(content[0]['text']) if content else {}
    except Exception as e:
        logger.warning(f"csm_customer_lookup({query!r}) failed: {e}")
        return []
    return data.get('matches') or []


def find_chargebee_customer_id_via_csm(query: str) -> str | None:
    """Chargebee-Customer-ID über den CSM-MCP (Planhat „CB Customer ID“), nur bei genau einem Treffer."""
    matches = csm_customer_lookup(query, limit=2)
    if len(matches) != 1:
        return None
    return matches[0].get('chargebee_customer_id') or None


def get_planhat_chargebee_customer_id(planhat_id: str, api_token: str) -> str | None:
    """Liest das Planhat-Feld „CB Customer ID“ einer Firma (GET /companies/{id})."""
    if not (planhat_id and api_token):
        return None
    try:
        resp = requests.get(f'{PLANHAT_BASE_URL}/companies/{planhat_id}',
                            headers={'Authorization': f'Bearer {api_token}'}, timeout=15)
        if not resp.ok:
            return None
        return ((resp.json() or {}).get('custom') or {}).get('CB Customer ID') or None
    except Exception as e:
        logger.warning(f"get_planhat_chargebee_customer_id({planhat_id!r}) failed: {e}")
        return None


def fetch_instance_info_from_csm(query: str) -> dict:
    """Holt Prod-/Sandbox-URL und -Serial über das Tool `customer_lookup` des CSM-MCP-Servers.

    `query` ist am besten die Kundennummer (Chargebee cf_debit_number), sonst der Firmenname.
    Liefert nur Werte, die eindeutig sind: Prod aus genau einem Treffer, Sandbox nur, wenn es
    genau eine aktive Sandbox im Instance Manager gibt. Ohne CSM_MCP_TOKEN, bei Fehlern oder
    Mehrdeutigkeit kommt ein leeres bzw. unvollständiges Dict zurück, dann fragt der Bot wie
    bisher beim CSM nach. Niemals raten.
    """
    matches = csm_customer_lookup(query, limit=2)
    if len(matches) != 1:
        return {}
    match = matches[0]
    info = {}
    if match.get('instance_url') and match.get('serial'):
        info['prod_url'] = match['instance_url']
        info['prod_serial'] = match['serial']
    sandboxes = [
        sb for sb in (match.get('sandbox_instances') or [])
        if sb.get('subscription_status') == 'active' and sb.get('in_instance_manager')
    ]
    if (len(sandboxes) == 1 and not match.get('sandbox_note')
            and not match.get('instance_url_is_sandbox_warning')):
        if sandboxes[0].get('instance_url') and sandboxes[0].get('serial'):
            info['sandbox_url'] = sandboxes[0]['instance_url']
            info['sandbox_serial'] = sandboxes[0]['serial']
    return info


def fetch_sandbox_url_from_chargebee(customer_id: str, api_key: str, site: str) -> str | None:
    """Fallback, wenn der Instance Manager eine frisch angelegte Sandbox noch nicht kennt:
    liest die Instanz-URL aus dem Custom Field „instance url“ der aktiven Sandbox-Subscription
    des Kunden in Chargebee. Nur bei genau einer aktiven Sandbox mit URL, sonst None (nie raten).
    Die Sandbox-Serial steht nicht in Chargebee, die fragt der Bot weiter beim CSM ab."""
    if not customer_id or not api_key:
        return None
    try:
        resp = requests.get(
            f"https://{site}.chargebee.com/api/v2/subscriptions",
            params={'customer_id[is]': customer_id, 'status[is]': 'active', 'limit': 20},
            auth=(api_key, ''), timeout=10,
        )
        if not resp.ok:
            return None
        subs = [e['subscription'] for e in resp.json().get('list', [])]
    except Exception as e:
        logger.warning(f"fetch_sandbox_url_from_chargebee({customer_id!r}) failed: {e}")
        return None
    urls = [
        s.get('cf_instance_url') for s in subs
        if any((i.get('item_price_id') or '').startswith('sandbox-') for i in s.get('subscription_items') or [])
        and s.get('cf_instance_url')
    ]
    return urls[0] if len(urls) == 1 else None


# ---------------------------------------------------------------------------
# Jira-Ticket (Spiegelung) — reales, verifiziertes Format (siehe CCS-1956).
# ---------------------------------------------------------------------------

def create_sandbox_mirroring_ticket(
    customer_name: str, prod_url: str, prod_serial: str, sandbox_url: str, sandbox_serial: str,
    slack_link: str | None = None, requested_by: str | None = None, reporter_email: str | None = None,
) -> dict | None:
    """Legt das Jira-Ticket für die Sandbox-Spiegelung im CCS-Projekt an.
    `requested_by` erscheint als „Requested by“ in der Beschreibung, `reporter_email` wird (falls in Jira
    eindeutig auffindbar) als Reporter gesetzt, statt des Kontos hinter dem Jira-Token.

    Format 1:1 aus dem realen Produktions-Ticket CCS-1956 übernommen: Projekt CCS,
    Issue-Type Task, feste generische Summary, Description mit Kundenname und den
    4 vom CSM eingetragenen Instanz-Werten (keine Platzhalter im finalen Ticket).

    Gibt None zurück wenn die Ticket-Erstellung fehlschlägt (Fehler wird geloggt) —
    ein Fehlschlag beim Ticket-Anlegen darf den Bot nicht crashen lassen. Der Aufrufer
    muss ein None-Ergebnis dem CSM verständlich melden statt es stillschweigend zu
    ignorieren.
    """
    from jira_handler import create_ccs_mirroring_ticket

    summary = "Mirror data from Prod to Sandbox"
    description = (
        "Hi Team,\n\n"
        f"for the customer *{customer_name}*, could you please mirror the data from "
        "their Prod instance to their Sandbox?\n\n"
        "*Prod/Source:*\n"
        f"URL: {prod_url}\n"
        f"Serial: {prod_serial}\n\n"
        "*Sandbox/Target:*\n"
        f"URL: {sandbox_url}\n"
        f"Serial: {sandbox_serial}\n\n"
        # Der Bot legt Tickets nur aus Slack an: Verweis auf den Slack-Verlauf statt auf
        # Zendesk. Tickets aus Zendesk (Pool-Routine, ccs-ticket-text.sh) behalten den Zendesk-Satz.
        + (f"Requested by: {requested_by}\n\n" if requested_by else "")
        + (f"* Request and further details in Slack: {slack_link}" if slack_link
           else "* Request and further details in the Slack thread of the CS Admin Bot.")
    )
    try:
        return create_ccs_mirroring_ticket(summary, description, reporter_email=reporter_email)
    except Exception as e:
        logger.warning(f"create_sandbox_mirroring_ticket({customer_name!r}) failed: {e}")
        return None
