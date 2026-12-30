import os
import sys

SLACK_BOT_TOKEN = os.environ.get('SLACK_BOT_TOKEN')
SLACK_SIGNING_SECRET = os.environ.get('SLACK_SIGNING_SECRET')
SLACK_CHANNEL_ID = os.environ.get('SLACK_CHANNEL_ID', '').split(',')[0].strip()
SLACK_CHANNEL_IDS: set[str] = {
    cid.strip() for cid in os.environ.get('SLACK_CHANNEL_ID', '').split(',') if cid.strip()
}
SLACK_CHANNEL_NAME = os.environ.get('SLACK_CHANNEL_NAME')
JIRA_SERVER_URL = os.environ.get('JIRA_SERVER_URL', '')
if JIRA_SERVER_URL and not JIRA_SERVER_URL.startswith('http'):
    JIRA_SERVER_URL = 'https://' + JIRA_SERVER_URL
JIRA_USER_EMAIL = os.environ.get('JIRA_USER_EMAIL')
JIRA_API_TOKEN = os.environ.get('JIRA_API_TOKEN')

# Vertragsanpassungs-Flow (optional — Flow ist deaktiviert wenn VERTRAGSANPASSUNG_CHANNEL_ID leer)
CHARGEBEE_API_KEY = os.environ.get('CHARGEBEE_API_KEY', '')
CHARGEBEE_SITE = os.environ.get('CHARGEBEE_SITE', 'xentral-dach')
PLANHAT_API_TOKEN = os.environ.get('PLANHAT_API_KEY', '') or os.environ.get('PLANHAT_API_TOKEN', '')
# Feste Planhat-Workspace-URL für Xentral (Tenant-ID aus App-URL)
PLANHAT_WORKSPACE_URL = 'https://ws.planhat.com/xentral/home/69941855813dcb5e78d08519'
# Wenn nicht separat gesetzt, wird derselbe Channel wie für den Improvement-Flow genutzt
VERTRAGSANPASSUNG_CHANNEL_ID = os.environ.get('VERTRAGSANPASSUNG_CHANNEL_ID') or SLACK_CHANNEL_ID

# CS Admin User IDs (dürfen #vertragsanpassung im Thread triggern)
# Mirjam Köberlein, Sara Vasiljevic
_DEFAULT_ADMIN_IDS = 'U07G83YH6RW,U07TRKK8BH9'
CS_ADMIN_USER_IDS: set[str] = set(
    os.environ.get('CS_ADMIN_USER_IDS', _DEFAULT_ADMIN_IDS).split(',')
)

# OPOS-Sperrprüfung: die eigentliche Logik läuft seit 2026-08-18 im ausgelagerten
# Service/Repo opos-sperrpruefung-bot (eigenes Team-Mitglied kann das dort pflegen,
# ohne Zugriff auf dieses Repo zu brauchen). Dieser Bot leitet nur noch
# reaction_added/message-Events aus dem OPOS-Channel dorthin weiter.
OPOS_CHANNEL_ID = os.environ.get('OPOS_CHANNEL_ID', 'C0BN9JM83ED')  # #opos-instance-blocking
OPOS_SERVICE_URL = os.environ.get('OPOS_SERVICE_URL', '')

# CSM-Steuerung ↔ Planhat Sync (POST /csm-sync, siehe csm_sync.py)
CSM_SYNC_SHEET_ID = os.environ.get('CSM_SYNC_SHEET_ID', '').strip()
CSM_SYNC_TOKEN = os.environ.get('CSM_SYNC_TOKEN', '').strip()

required_credentials = {
    'SLACK_BOT_TOKEN': SLACK_BOT_TOKEN,
    'SLACK_SIGNING_SECRET': SLACK_SIGNING_SECRET,
    'SLACK_CHANNEL_ID': SLACK_CHANNEL_ID or None,
    'SLACK_CHANNEL_NAME': SLACK_CHANNEL_NAME,
    'JIRA_SERVER_URL': JIRA_SERVER_URL,
    'JIRA_USER_EMAIL': JIRA_USER_EMAIL,
    'JIRA_API_TOKEN': JIRA_API_TOKEN,
}

missing_credentials = [key for key, value in required_credentials.items() if not value]
if missing_credentials:
    print(f"Error: Missing required credentials: {', '.join(missing_credentials)}")
    sys.exit(1)
