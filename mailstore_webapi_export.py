#!/usr/bin/env python3
"""
MailStore Web API Exporter
==========================
Esporta email da MailStore Server via la Web Access REST API (porta 8462 default).
A differenza dell'export IMAP (mailstore_export.py), accede a TUTTI gli archivi
visibili all'utente compliance, non solo a quello dell'utente IMAP loggato.

Auth: Bearer token OAuth2 (da incollare a inizio export — validità ~1h).
Per estrarlo dal browser:
  1. Logga in MailStore Web Access (https://HOST:8462/app/)
  2. DevTools → Network → seleziona una qualunque request /api/...
  3. Header "Authorization: Bearer XXXX" → copia XXXX

Stdlib only. Python 3.8+. Cross-platform.
"""

from __future__ import annotations

import argparse
import email
import email.policy
import email.utils
import getpass
import hashlib
import http.client
import http.cookiejar
import json
import logging
import os
import random
import re
import shutil
import signal
import sqlite3
import ssl
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Riusa utility dallo script IMAP (sanitize, build_filename, ecc.)
try:
    from mailstore_export import (
        sanitize_component, build_filename, decode_subject, parse_imap_date,
        StateDB, Progress, sym, hr, banner, section, ask, ask_int, ask_yes_no,
        ask_password, ask_path, parse_selection, select_folders_interactive,
        _is_interactive_tty, IS_MACOS, MAX_FILENAME_LEN,
    )
except ImportError as e:
    print(f"ERRORE: mailstore_export.py deve essere nella stessa cartella. ({e})",
          file=sys.stderr)
    sys.exit(1)


# ============================================================
# .ENV LOADER
# ============================================================

def load_env_file(path: Path | None = None) -> dict[str, str]:
    """Carica un file .env stile KEY=VALUE.

    Supporta:
      - commenti con #
      - righe vuote
      - valori tra virgolette singole/doppie
      - prefissi tipo `export KEY=VAL` (per compat con shell)

    Variabili riconosciute dallo script:
      MAILSTORE_HOST, MAILSTORE_PORT, MAILSTORE_USER, MAILSTORE_PASSWORD,
      MAILSTORE_TOKEN, MAILSTORE_OUTPUT, MAILSTORE_WORKERS
    """
    if path is None:
        path = Path(__file__).resolve().parent / '.env'
    if not path.exists():
        return {}
    env: dict[str, str] = {}
    try:
        for raw in path.read_text(encoding='utf-8').splitlines():
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            if line.startswith('export '):
                line = line[7:].lstrip()
            if '=' not in line:
                continue
            k, _, v = line.partition('=')
            k = k.strip()
            v = v.strip()
            # Strip surrounding quotes
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                v = v[1:-1]
            if k:
                env[k] = v
    except OSError:
        return {}
    return env


# ============================================================
# WEB API CLIENT
# ============================================================

class ApiError(Exception):
    """Errore generico dell'API MailStore."""
    def __init__(self, status: int, message: str, body: bytes = b''):
        super().__init__(f'HTTP {status}: {message}')
        self.status = status
        self.message = message
        self.body = body


class AuthExpired(ApiError):
    """Token scaduto (HTTP 401)."""
    pass


def build_search_payload(query: str, scope: dict, folder: str | None,
                         recurse: bool = True) -> dict:
    """JSON body per POST /api/searches con query full-text.

    Ordine e set completo delle chiavi ricalcano il payload che MailStore Web
    Access invia dal browser (catturato via DevTools): la validazione dell'API
    sembra richiederle tutte, anche a null. `scope` sceglie i campi:
    subject / body (default True), addresses / attachments /
    attachment_contents (default False).

    Indirizzi e nomi allegati sono opt-in: una parola presente in From/To
    (es. il dominio aziendale) farebbe corrispondere TUTTE le email
    dell'archivio, non solo quelle che la contengono in oggetto o corpo.
    """
    return {
        'querySubject':            bool(scope.get('subject', True)),
        'queryFromToCcBcc':        bool(scope.get('addresses', False)),
        'queryMessageBody':        bool(scope.get('body', True)),
        'queryAttachments':        bool(scope.get('attachments', False)),
        'queryAttachmentContents': bool(scope.get('attachment_contents', False)),
        'hasAttachments':          None,
        'folderRecurse':           bool(recurse),
        'query':                   query,
        'from':                    None,
        'to':                      None,
        'folder':                  folder or None,
        'priority':                'NotSpecified',
        'sizeMin':                 None,
        'sizeMax':                 None,
    }


def search_scope_from_args(args) -> dict:
    """Campi di ricerca dai flag CLI di --search. Default: oggetto + corpo;
    indirizzi e allegati solo se richiesti esplicitamente."""
    return {
        'subject':             not args.search_no_subject,
        'body':                not args.search_no_body,
        'addresses':           bool(args.search_addresses),
        'attachments':         bool(args.search_attachments),
        'attachment_contents': bool(args.search_attachment_contents),
    }


class WebClient:
    """Client HTTP per la Web Access API di MailStore.

    Supporta due modalità di auth:
      - Bearer token statico (passa `token`)
      - Username/password con auto-refresh (passa `username` + `password`)

    I token MailStore scadono in 300s (5 min). Con user/password il client si
    rilogga automaticamente quando il token sta per scadere o riceve un 401.
    """

    def __init__(self, base_url: str, token: str | None = None,
                 username: str | None = None, password: str | None = None,
                 verify_tls: bool = False, timeout: float = 60.0):
        if not token and not (username and password):
            raise ValueError('Servono token oppure username+password')
        self.base_url = base_url.rstrip('/')
        self.token = token
        self.username = username
        self.password = password
        self.timeout = timeout
        self._local = threading.local()  # opener per-thread
        self._verify_tls = verify_tls
        # auto-refresh state
        self._expires_at: float = 0.0  # epoch seconds
        self._auth_lock = threading.Lock()

    def authenticate(self) -> None:
        """Esegue POST /api/authenticate/internal con username+password.

        Aggiorna self.token e self._expires_at. Thread-safe.
        Solleva AuthExpired se le credenziali sono sbagliate.
        """
        if not (self.username and self.password):
            raise AuthExpired(401, 'Nessuna credenziale per il refresh', b'')
        body = {
            'username': self.username,
            'password': self.password,
            'trustedDeviceToken': None,
        }
        data = json.dumps(body).encode('utf-8')
        url = self.base_url + '/api/authenticate/internal'
        ctx = (ssl.create_default_context() if self._verify_tls
               else ssl._create_unverified_context())
        # Usiamo un opener fresco (auth è stateless con Bearer dopo)
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ctx),
        )
        # MailStore Web API richiede alcuni header che il browser invia sempre
        opener.addheaders = [
            ('User-Agent', 'Mozilla/5.0 mailstore-webapi-export/1.0'),
            ('Accept', 'application/json, text/plain, */*'),
            ('Accept-Language', 'en-US,en;q=0.9'),
            ('Origin', self.base_url),
            ('Referer', f'{self.base_url}/app/login'),
            ('ms-apiurl', f'{self.base_url}/api'),
        ]
        # Content-Type va sulla request (POST con body), non sull'opener
        req = urllib.request.Request(
            url, data=data, method='POST',
            headers={'Content-Type': 'application/json'},
        )
        try:
            resp = opener.open(req, timeout=self.timeout)
            raw = resp.read()
            payload = json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            err_body = e.read()
            err_msg = err_body.decode('utf-8', errors='replace')[:400]
            try:
                j = json.loads(err_body)
                err_msg = j.get('message') or err_msg
            except Exception:
                pass
            raise AuthExpired(e.code,
                              f'Login fallito (HTTP {e.code}): {err_msg}',
                              err_body)
        except (urllib.error.URLError, OSError) as e:
            raise ApiError(0, f'Errore di rete al login: {e}', b'')

        ti = payload.get('tokenInformation') or {}
        tok = ti.get('access_token')
        ttl = ti.get('expires_in', 300)
        if not tok:
            raise AuthExpired(0, f'Login senza access_token. '
                                 f'Risposta: {payload}', b'')
        if payload.get('mfaCodeRequired'):
            raise AuthExpired(0, 'MFA richiesta — non supportato in questo script',
                              b'')
        self.token = tok
        # margine di 30s per refresh anticipato
        self._expires_at = time.time() + max(60, ttl - 30)

    def _ensure_token(self) -> None:
        """Garantisce un token valido. Chiama authenticate() se serve."""
        if not self.username or not self.password:
            return  # modalità token statico, l'utente lo gestisce
        with self._auth_lock:
            if not self.token or time.time() >= self._expires_at:
                self.authenticate()

    def _get_opener(self):
        """Restituisce un opener urllib per il thread corrente."""
        if not hasattr(self._local, 'opener'):
            ctx = (ssl.create_default_context() if self._verify_tls
                   else ssl._create_unverified_context())
            https_handler = urllib.request.HTTPSHandler(context=ctx)
            jar = http.cookiejar.CookieJar()
            cookie_handler = urllib.request.HTTPCookieProcessor(jar)
            opener = urllib.request.build_opener(https_handler, cookie_handler)
            opener.addheaders = [
                ('User-Agent', 'mailstore-webapi-export/1.0'),
                ('Accept', 'application/json, application/octet-stream, */*'),
            ]
            self._local.opener = opener
        return self._local.opener

    def request(self, method: str, path: str,
                json_body=None, params: dict | None = None,
                expect_binary: bool = False) -> tuple[int, dict, bytes]:
        # Auto-refresh prima della call se in scadenza
        self._ensure_token()

        url = path if path.startswith('http') else self.base_url + path
        if params:
            sep = '&' if '?' in url else '?'
            url = url + sep + urllib.parse.urlencode(params)

        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode('utf-8')

        def _do_request():
            headers = {'Authorization': f'Bearer {self.token}'}
            if json_body is not None:
                headers['Content-Type'] = 'application/json'
            req = urllib.request.Request(url, data=data, headers=headers,
                                          method=method)
            return self._get_opener().open(req, timeout=self.timeout)

        last_err = None
        auth_retried = False
        for attempt in range(3):
            try:
                resp = _do_request()
                status = resp.status
                hdrs = dict(resp.headers.items())
                body = resp.read()
                return status, hdrs, body
            except urllib.error.HTTPError as e:
                status = e.code
                hdrs = dict(e.headers.items())
                body = e.read()
                if status == 401:
                    # Prova un refresh, poi un retry
                    if self.username and self.password and not auth_retried:
                        try:
                            with self._auth_lock:
                                self.authenticate()
                        except (AuthExpired, ApiError):
                            raise AuthExpired(401, 'Refresh fallito', body)
                        auth_retried = True
                        continue
                    raise AuthExpired(401, 'Token scaduto o non valido', body)
                # Retry transitorio su 5xx (server temporaneamente occupato).
                # Eccezione: il 500 "cached search expired" NON va ritentato qui,
                # va gestito a monte ricreando la search (vedi export_folder).
                # NB: alcuni 500 sono permanenti ("could not be entirely
                # retrieved from the archive" = messaggio corrotto nello storage):
                # un retry in più è innocuo e li lascia comunque fallire.
                transient_5xx = status in (502, 503, 504) or (
                    status == 500 and b'cached search' not in body.lower())
                if transient_5xx and attempt < 2:
                    last_err = e
                    time.sleep(1.0 * (attempt + 1))
                    continue
                msg = body.decode('utf-8', errors='replace')[:300]
                try:
                    j = json.loads(body)
                    msg = j.get('message') or msg
                except Exception:
                    pass
                raise ApiError(status, msg, body)
            except http.client.IncompleteRead as e:
                # Body HTTP troncato a metà download (rete instabile o server che
                # chiude la connessione). IncompleteRead NON è un OSError: senza
                # questo ramo dedicato non verrebbe MAI ritentata. Retry+backoff.
                last_err = e
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise ApiError(0, f'Download troncato (IncompleteRead): {e}', b'')
            except (urllib.error.URLError, TimeoutError, OSError,
                    http.client.HTTPException) as e:
                last_err = e
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise ApiError(0, f'Errore di rete: {e}', b'')

        raise ApiError(0, f'Esauriti i retry: {last_err}', b'')

    def _json(self, method: str, path: str, **kw):
        status, hdrs, body = self.request(method, path, **kw)
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            raise ApiError(status, f'JSON non valido in risposta: {e}', body)

    # ---- High-level methods ----

    def get_archives(self) -> list[dict]:
        return self._json('GET', '/api/archives')

    def get_folders(self, archive_name: str,
                    folder_path: str | None = None) -> list[dict]:
        params = {'archiveName': archive_name}
        if folder_path:
            params['folderPath'] = folder_path
        return self._json('GET', '/api/folders', params=params)

    def list_all_folders(self, archive_name: str) -> list[str]:
        """BFS attraverso tutte le cartelle di un archivio.

        Restituisce i fullPath (es. 'Exchange admin/Posta in arrivo')
        — senza prefisso archive_name. Archivi vuoti (404 su root) → [].
        """
        result: list[str] = []
        seen: set[str] = set()
        queue: list[str | None] = [None]  # None = root
        while queue:
            parent = queue.pop(0)
            try:
                children = self.get_folders(archive_name, parent)
            except ApiError as e:
                if parent is None and e.status == 404:
                    return []  # archivio vuoto
                if parent is None:
                    raise
                continue  # cartella interna con problemi: skip
            for f in children:
                fp = f.get('fullPath')
                if not fp or fp in seen:
                    continue
                seen.add(fp)
                result.append(fp)
                if f.get('hasChildren'):
                    queue.append(fp)
        return result

    # ---- Search lifecycle ----

    def create_search(self, folder: str, recursive: bool = False,
                      sort_criteria: str = 'd-desc') -> str:
        """Crea una search di ENUMERAZIONE cartella (tutti i messaggi, nessuna
        query testuale). Usata da export/analyze/count: payload storico,
        volutamente invariato."""
        body = {
            'querySubject': False,
            'queryFromToCcBcc': False,
            'queryMessageBody': False,
            'queryAttachments': False,
            'queryAttachmentContents': False,
            'folder': folder,
            'folderRecurse': recursive,
            'hasAttachments': None,
        }
        return self._post_search(body, sort_criteria)

    def create_text_search(self, query: str, scope: dict, folder: str | None,
                           recursive: bool = True,
                           sort_criteria: str = 'd-desc') -> str:
        """Crea una ricerca FULL-TEXT. `scope` sceglie i campi (vedi
        build_search_payload). Usa il payload completo catturato dal browser:
        l'API rifiuta le ricerche testuali con chiavi mancanti."""
        body = build_search_payload(query, scope, folder, recurse=recursive)
        return self._post_search(body, sort_criteria)

    def _post_search(self, body: dict, sort_criteria: str) -> str:
        data = self._json('POST', '/api/searches',
                          params={'sortCriteria': sort_criteria},
                          json_body=body)
        sid = data.get('searchId')
        if not sid:
            raise ApiError(0, f'create_search senza searchId: {data}', b'')
        return sid

    def get_search_status(self, search_id: str) -> dict:
        return self._json('GET', f'/api/searches/{search_id}')

    def wait_search_done(self, search_id: str, timeout: float = 600.0,
                         poll_interval: float = 0.5) -> int:
        """Polla fino a completamento VERO della search.

        IMPORTANTE: durante il polling `foundMessageCount` rimane 0 anche se la
        search trova messaggi. Si aggiorna solo quando lo status cambia da
        "Active" → terminale. Quindi non basta vedere progress=100, dobbiamo
        attendere il cambio di status (o usare /results per il count finale).

        Restituisce il foundMessageCount dell'ultima risposta (può essere
        inaffidabile — usare get_search_count() per il valore autorevole).
        """
        deadline = time.time() + timeout
        consecutive_100 = 0
        last_st: dict = {}
        while time.time() < deadline:
            st = self.get_search_status(search_id)
            last_st = st
            err = st.get('errorCode')
            if err and err != 'None':
                raise ApiError(0, f'Search error: {err} - {st.get("errorMessage")}', b'')
            status = (st.get('status') or '').lower()
            progress = st.get('progress', 0)
            if status != 'active':
                # Stato terminale (Done/Completed/...): la search ha finito
                return st.get('foundMessageCount', 0) or 0
            # Safety net: se progress=100 stabile per 3 cicli, esci comunque
            if progress >= 100:
                consecutive_100 += 1
                if consecutive_100 >= 3:
                    return st.get('foundMessageCount', 0) or 0
            else:
                consecutive_100 = 0
            time.sleep(poll_interval)
        raise ApiError(0, f'Timeout su search {search_id} '
                          f'(last={last_st})', b'')

    def get_search_count(self, search_id: str) -> int:
        """Restituisce il messageCount autorevole della search via /results."""
        res = self.get_search_results(search_id, 0, 0)
        return int(res.get('messageCount', 0) or 0)

    def get_search_results(self, search_id: str, start: int, count: int,
                           sort_criteria: str = 'd-desc') -> dict:
        return self._json('GET', f'/api/searches/{search_id}/results',
                          params={'messageIndexStart': start,
                                  'messageCount': count,
                                  'sortCriteria': sort_criteria})

    # ---- Message download ----

    def download_message(self, gid: int, mid: int) -> bytes:
        status, hdrs, body = self.request(
            'GET', f'/api/messages/{gid}/{mid}/download/'
        )
        return body

    def get_message_archive_info(self, gid: int, mid: int) -> dict:
        return self._json('GET', f'/api/messages/{gid}/{mid}/archiveinfo')


# ============================================================
# STATE DB EXTENSION
# ============================================================

class WebApiStateDB(StateDB):
    """Estende StateDB con tracking per messaggi API (per gid/mid)."""

    def __init__(self, db_path: Path):
        super().__init__(db_path)
        conn = self._connect()
        # 1) Tabelle base (senza l'indice su message_id: la colonna potrebbe
        #    non esistere ancora sui DB pre-esistenti)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS exported_api (
                api_key TEXT PRIMARY KEY,    -- "gid/mid"
                gid INTEGER NOT NULL,
                mid INTEGER NOT NULL,
                archive TEXT,
                folder TEXT,
                msg_hash TEXT,
                message_id TEXT,
                filename TEXT,
                size INTEGER,
                exported_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_api_archive ON exported_api(archive);
            CREATE INDEX IF NOT EXISTS idx_api_folder ON exported_api(folder);

            CREATE TABLE IF NOT EXISTS folder_counts (
                archive TEXT NOT NULL,
                folder TEXT NOT NULL,         -- fullPath compreso archive prefix
                found_count INTEGER NOT NULL, -- quanti messaggi la search ha trovato
                last_seen REAL NOT NULL,
                PRIMARY KEY (archive, folder)
            );

            CREATE TABLE IF NOT EXISTS failed_messages (
                api_key TEXT PRIMARY KEY,    -- "gid/mid"
                gid INTEGER NOT NULL,
                mid INTEGER NOT NULL,
                archive TEXT,
                folder TEXT,
                subject TEXT,
                email_date TEXT,             -- ISO header Date: o JSON date
                error_type TEXT NOT NULL,    -- es. 'PermissionError', 'EmptyBody'
                error_msg TEXT,
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 1
            );
            CREATE INDEX IF NOT EXISTS idx_failed_archive
                ON failed_messages(archive);
            CREATE INDEX IF NOT EXISTS idx_failed_error_type
                ON failed_messages(error_type);
        """)
        # 2) Migrazione: aggiungi message_id ai DB pre-esistenti
        try:
            conn.execute("ALTER TABLE exported_api ADD COLUMN message_id TEXT")
        except sqlite3.OperationalError:
            pass  # colonna già esistente
        # 2b) Migrazione: aggiungi status (codice HTTP) a failed_messages.
        #     0 = errore non-HTTP (rete, IncompleteRead, body vuoto, ecc.).
        try:
            conn.execute(
                "ALTER TABLE failed_messages ADD COLUMN status INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass  # colonna già esistente
        # 3) Solo ora l'indice su message_id può essere creato in sicurezza
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_message_id "
            "ON exported_api(message_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_failed_status "
            "ON failed_messages(status)"
        )
        conn.commit()

    def record_folder_count(self, archive: str, folder: str, count: int) -> None:
        conn = self._connect()
        conn.execute(
            'INSERT OR REPLACE INTO folder_counts '
            '(archive, folder, found_count, last_seen) VALUES (?, ?, ?, ?)',
            (archive, folder, int(count), time.time())
        )
        conn.commit()

    def is_api_exported(self, gid: int, mid: int) -> bool:
        key = f'{gid}/{mid}'
        cur = self._connect().execute(
            'SELECT 1 FROM exported_api WHERE api_key = ? LIMIT 1', (key,))
        return cur.fetchone() is not None

    def has_api_message_id(self, message_id: str) -> bool:
        if not message_id:
            return False
        cur = self._connect().execute(
            'SELECT 1 FROM exported_api WHERE message_id = ? LIMIT 1',
            (message_id,))
        return cur.fetchone() is not None

    def mark_api_exported(self, gid: int, mid: int, archive: str, folder: str,
                          msg_hash: str, filename: str, size: int,
                          message_id: str = ''):
        conn = self._connect()
        conn.execute(
            'INSERT OR REPLACE INTO exported_api '
            '(api_key, gid, mid, archive, folder, msg_hash, message_id, '
            'filename, size, exported_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (f'{gid}/{mid}', gid, mid, archive, folder, msg_hash, message_id,
             filename, size, time.time())
        )
        conn.commit()

    def api_stats(self) -> dict:
        cur = self._connect().execute(
            'SELECT COUNT(*), COALESCE(SUM(size), 0) FROM exported_api')
        count, total_size = cur.fetchone()
        return {'count': count or 0, 'total_size': total_size or 0}

    def get_exported_keys_for_folder(self, archive: str, folder: str) -> set[str]:
        cur = self._connect().execute(
            'SELECT api_key FROM exported_api WHERE archive = ? AND folder = ?',
            (archive, folder))
        return {row[0] for row in cur.fetchall()}

    # ---- failed_messages ----

    def mark_api_failed(self, gid: int, mid: int, archive: str, folder: str,
                        subject: str, email_date: str,
                        error_type: str, error_msg: str,
                        status: int = 0) -> None:
        """Registra (o aggiorna) un fallimento permanente per gid/mid.

        `status` è il codice HTTP (0 se errore non-HTTP: rete, IncompleteRead…).
        Se la chiave esiste già, incrementa attempts e aggiorna last_seen ed
        error_type/error_msg/status (l'ultimo errore vince).
        """
        key = f'{gid}/{mid}'
        now = time.time()
        conn = self._connect()
        conn.execute(
            'INSERT INTO failed_messages '
            '(api_key, gid, mid, archive, folder, subject, email_date, '
            'error_type, error_msg, status, first_seen, last_seen, attempts) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1) '
            'ON CONFLICT(api_key) DO UPDATE SET '
            '  last_seen = excluded.last_seen, '
            '  error_type = excluded.error_type, '
            '  error_msg = excluded.error_msg, '
            '  status = excluded.status, '
            '  attempts = failed_messages.attempts + 1',
            (key, gid, mid, archive, folder, subject, email_date,
             error_type, error_msg, int(status), now, now)
        )
        conn.commit()

    def clear_failed(self, gid: int, mid: int) -> None:
        """Rimuove gid/mid da failed_messages (es. dopo un retry riuscito)."""
        conn = self._connect()
        conn.execute('DELETE FROM failed_messages WHERE api_key = ?',
                     (f'{gid}/{mid}',))
        conn.commit()

    def failed_for_retry(self, archive: str | None = None,
                         skip_permanent: bool = False) -> list[dict]:
        """Righe di failed_messages come item pronti per il re-download.

        Ritorna dict con le chiavi attese da download_and_save: gid, mid,
        subject, date, folder. Filtra opzionalmente per archivio e/o salta i
        fallimenti permanenti (messaggio corrotto lato MailStore)."""
        sql = ('SELECT gid, mid, archive, folder, subject, email_date, '
               'status, error_type, error_msg FROM failed_messages')
        params: list = []
        if archive:
            sql += ' WHERE archive = ?'
            params.append(archive)
        rows = self._connect().execute(sql, params).fetchall()
        out: list[dict] = []
        for r in rows:
            if skip_permanent and _is_permanent_failure(r[6], r[7], r[8]):
                continue
            out.append({
                'gid': r[0], 'mid': r[1], 'archive': r[2], 'folder': r[3],
                'subject': r[4] or '', 'date': r[5] or '',
            })
        return out

    def exported_counts_by_folder(self) -> dict:
        """Mappa (archive, folder) -> numero di .eml esportati."""
        cur = self._connect().execute(
            'SELECT archive, folder, COUNT(*) FROM exported_api '
            'GROUP BY archive, folder')
        return {(r[0], r[1]): r[2] for r in cur.fetchall()}

    def failed_counts_by_folder(self) -> dict:
        """Mappa (archive, folder) -> numero di messaggi falliti."""
        cur = self._connect().execute(
            'SELECT archive, folder, COUNT(*) FROM failed_messages '
            'GROUP BY archive, folder')
        return {(r[0], r[1]): r[2] for r in cur.fetchall()}

    def all_folder_counts(self) -> list[dict]:
        """Tutte le righe di folder_counts (count atteso per cartella)."""
        cur = self._connect().execute(
            'SELECT archive, folder, found_count FROM folder_counts '
            'ORDER BY archive, folder')
        return [{'archive': r[0], 'folder': r[1], 'found': r[2]}
                for r in cur.fetchall()]

    def is_api_failed(self, gid: int, mid: int) -> bool:
        cur = self._connect().execute(
            'SELECT 1 FROM failed_messages WHERE api_key = ? LIMIT 1',
            (f'{gid}/{mid}',))
        return cur.fetchone() is not None

    def get_failed_keys(self) -> set[str]:
        """Tutti gli api_key (gid/mid) attualmente marcati failed."""
        cur = self._connect().execute('SELECT api_key FROM failed_messages')
        return {row[0] for row in cur.fetchall()}

    def all_failed(self) -> list[dict]:
        """Ritorna tutta la tabella failed_messages come list of dict."""
        cur = self._connect().execute(
            'SELECT gid, mid, archive, folder, subject, email_date, '
            'error_type, error_msg, status, first_seen, last_seen, attempts '
            'FROM failed_messages ORDER BY archive, folder, email_date')
        out = []
        for row in cur.fetchall():
            status = row[8] or 0
            out.append({
                'gid': row[0], 'mid': row[1], 'archive': row[2],
                'folder': row[3], 'subject': row[4], 'email_date': row[5],
                'error_type': row[6], 'error_msg': row[7],
                'status': status,
                'permanent': _is_permanent_failure(status, row[6], row[7]),
                'first_seen': datetime.fromtimestamp(row[9]).isoformat(timespec='seconds'),
                'last_seen': datetime.fromtimestamp(row[10]).isoformat(timespec='seconds'),
                'attempts': row[11],
            })
        return out

    def failed_stats(self) -> dict:
        """Conteggi e breakdown per error_type, status HTTP e archivio."""
        conn = self._connect()
        total = conn.execute(
            'SELECT COUNT(*) FROM failed_messages').fetchone()[0]
        by_type = conn.execute(
            'SELECT error_type, COUNT(*) FROM failed_messages '
            'GROUP BY error_type ORDER BY 2 DESC').fetchall()
        by_status = conn.execute(
            'SELECT COALESCE(status, 0), COUNT(*) FROM failed_messages '
            'GROUP BY status ORDER BY 2 DESC').fetchall()
        by_archive = conn.execute(
            'SELECT archive, COUNT(*) FROM failed_messages '
            'GROUP BY archive ORDER BY 2 DESC').fetchall()
        # Permanente vs transitorio: serve leggere status+type+msg riga per riga.
        rows = conn.execute(
            'SELECT COALESCE(status, 0), error_type, error_msg '
            'FROM failed_messages').fetchall()
        permanent = sum(1 for r in rows if _is_permanent_failure(r[0], r[1], r[2]))
        return {
            'count': total,
            'permanent': permanent,
            'transient': total - permanent,
            'by_error_type': [{'type': r[0], 'count': r[1]} for r in by_type],
            'by_status': [{'status': r[0], 'count': r[1]} for r in by_status],
            'by_archive': [{'archive': r[0], 'count': r[1]} for r in by_archive],
        }


# ============================================================
# INTERACTIVE: ARCHIVE SELECTION
# ============================================================

def select_archives_interactive(archives: list[dict]) -> list[str]:
    """
    Selettore multi-archivio (riusa la UI di select_folders_interactive
    presentando i nomi archivi come "cartelle").
    """
    # Mostra solo gli archivi con cartelle (gli altri sono vuoti via API)
    items = [a['name'] for a in archives]
    if not items:
        print('Nessun archivio disponibile.')
        return []
    print()
    print(f'{len(items)} archivi disponibili.')
    print('Stessa interfaccia del selettore cartelle.')
    return select_folders_interactive(items)


# ============================================================
# EXPORT LOGIC
# ============================================================

def safe_local_path_for(archive: str, folder_path: str,
                        output_root: Path) -> Path:
    """
    Costruisce il path locale per un messaggio.
    folder_path è il valore in arrivo dall'API ("admin/Exchange ricoveri/Archive")
    oppure ("archive_name/sotto/cartella") — già include il nome archivio.
    """
    parts = [p for p in folder_path.split('/') if p]
    safe = [sanitize_component(p) for p in parts]
    return output_root.joinpath(*safe) if safe else output_root


def _item_dt(item: dict):
    """datetime NAIVE (UTC) dalla data ISO di un item di ricerca, o None."""
    ds = item.get('date')
    if not ds:
        return None
    try:
        return datetime.fromisoformat(ds.replace('Z', '+00:00')).replace(
            tzinfo=None)
    except (ValueError, AttributeError):
        return None


def _build_date_intervals(years: set, months: set,
                          date_from=None, date_to=None):
    """Traduce il filtro (anni/mesi o range esplicito) in una lista di intervalli
    di data (lo, hi) datetime INCLUSIVI, ordinati per `hi` DECRESCENTE (per
    combaciare con i risultati d-desc) e fusi se adiacenti/sovrapposti.

    Ritorna None se il filtro NON è esprimibile come intervalli (soli mesi senza
    anno: ricorrono ogni anno) o se non c'è filtro: in quei casi si usa il
    vecchio percorso per-item. `date_from`/`date_to` (se presenti) hanno la
    precedenza su anni/mesi.
    """
    years = years or set()
    months = months or set()
    intervals = []
    if date_from or date_to:
        lo = date_from or datetime(1, 1, 1)
        hi = date_to or datetime(9999, 12, 31, 23, 59, 59)
        intervals.append((lo, hi))
    elif years and months:
        for y in sorted(years):
            for m in sorted(months):
                lo = datetime(y, m, 1)
                nxt = datetime(y + 1, 1, 1) if m == 12 else datetime(y, m + 1, 1)
                intervals.append((lo, nxt - timedelta(seconds=1)))
    elif years:
        for y in sorted(years):
            intervals.append((datetime(y, 1, 1),
                              datetime(y, 12, 31, 23, 59, 59)))
    else:
        return None  # soli mesi o nessun filtro -> non esprimibile a intervalli

    if not intervals:
        return None
    intervals.sort()  # per lo ascendente
    merged = [intervals[0]]
    for lo, hi in intervals[1:]:
        plo, phi = merged[-1]
        if lo <= phi + timedelta(seconds=1):  # adiacenti o sovrapposti
            merged[-1] = (plo, max(phi, hi))
        else:
            merged.append((lo, hi))
    merged.sort(key=lambda iv: iv[1], reverse=True)  # hi desc, come lo scan
    return merged


def _span_in_sorted(total: int, lo, hi, dt_at) -> tuple:
    """Estremi [start, end) degli indici i cui messaggi hanno lo <= data <= hi,
    su una search ordinata per data DECRESCENTE. dt_at(i) -> datetime|None
    (None = "più piccolo di tutto": le mail senza data scivolano in coda).

    Due ricerche binarie: start = primo i con data <= hi (i più nuovi di hi sono
    esclusi), end = primo i con data < lo (i più vecchi del range). O(log total).
    """
    if total <= 0:
        return 0, 0

    def first_le(threshold) -> int:        # primo i con dt(i) <= threshold
        a, b = 0, total
        while a < b:
            m = (a + b) // 2
            d = dt_at(m)
            if d is not None and d > threshold:
                a = m + 1
            else:
                b = m
        return a

    def first_lt(threshold) -> int:        # primo i con dt(i) <  threshold
        a, b = 0, total
        while a < b:
            m = (a + b) // 2
            d = dt_at(m)
            if d is not None and d >= threshold:
                a = m + 1
            else:
                b = m
        return a

    start = first_le(hi)
    end = first_lt(lo)
    return (start, end) if end > start else (start, start)


def _count_years_in_sorted(total: int, years: set, year_at) -> tuple:
    """Conta i messaggi il cui anno è in `years`, data una search ordinata per
    data DECRESCENTE (d-desc) di dimensione `total` e una callable
    year_at(index) -> int|None.

    Sfrutta la monotonia: per ogni anno trova gli estremi del suo blocco con una
    ricerca binaria — O(len(years) * log total) sonde, niente paginazione piena.
    Le mail senza data (year None) finiscono in fondo e non rientrano in alcun
    anno (coerente con il filtro). Ritorna (count, spans) con spans = lista di
    (year, start, end) intervalli [start, end) per ciascun anno presente.
    """
    if total <= 0 or not years:
        return 0, []

    def first_index_below(threshold: int) -> int:
        # Primo indice i con year_at(i) < threshold (None == "più piccolo di
        # tutto": le mail senza data scivolano in coda).
        lo, hi = 0, total
        while lo < hi:
            mid = (lo + hi) // 2
            y = year_at(mid)
            if y is not None and y >= threshold:
                lo = mid + 1
            else:
                hi = mid
        return lo

    count = 0
    spans = []
    for y in sorted(years, reverse=True):
        start = first_index_below(y + 1)   # primo i con year <= y
        end = first_index_below(y)         # primo i con year <  y
        if end > start:
            count += end - start
            spans.append((y, start, end))
    return count, spans


def folder_filtered_count(client: WebClient, search_id: str, total: int,
                          years: set, months: set,
                          logger: logging.Logger,
                          date_intervals=None) -> int:
    """Conteggio di una cartella RIFERITO al filtro data, calcolato lato client
    sui risultati ordinati per data (la search di MailStore non accetta filtri
    data lato server: testato, qualunque campo data dà HTTP 400).

    Anni / anno+mese / range espliciti diventano intervalli e si contano
    ESATTAMENTE sommando le finestre [start,end) via ricerca binaria (poche
    sonde, nessuna scansione completa). Soli mesi (non esprimibili a intervalli)
    si contano paginando per-item. Senza filtri ritorna `total`."""
    if date_intervals is None:
        date_intervals = _build_date_intervals(years, months)
    if not date_intervals and not months:
        return total
    if total <= 0:
        return 0

    _cache: dict = {}

    def dt_at(i: int):
        if i in _cache:
            return _cache[i]
        try:
            res = client.get_search_results(search_id, i, 1)
            items = res.get('searchResultItems') or []
            d = _item_dt(items[0]) if items else None
        except Exception:
            d = None
        _cache[i] = d
        return d

    if date_intervals:
        n = 0
        for lo, hi in date_intervals:
            s, e = _span_in_sorted(total, lo, hi, dt_at)
            n += max(0, e - s)
        return n

    # Soli mesi (senza anno): non esprimibile a intervalli. Pagina contando.
    n = 0
    i = 0
    while i < total:
        page = min(300, total - i)
        try:
            res = client.get_search_results(search_id, i, page)
        except Exception:
            break
        items = res.get('searchResultItems') or []
        if not items:
            break
        for it in items:
            _yr, mo = _item_year_month(it)
            if mo in months:
                n += 1
        i += len(items)
    return n


def count_folder(client: WebClient, archive: str, folder_path: str,
                 logger: logging.Logger,
                 years: set = None, months: set = None,
                 date_intervals=None) -> int:
    """Message count of one folder (creates a search, reads its count).

    Se `years`/`months`/`date_intervals` sono passati, il conteggio è riferito a
    quel filtro (lato client sui risultati ordinati per data)."""
    api_folder = f'{archive}/{folder_path}' if folder_path else archive
    years = years or set()
    months = months or set()
    for attempt in range(3):
        try:
            sid = client.create_search(folder=api_folder, recursive=False)
            client.wait_search_done(sid)
            total = client.get_search_count(sid)
            return folder_filtered_count(client, sid, total, years, months,
                                         logger, date_intervals=date_intervals)
        except AuthExpired:
            raise
        except ApiError as e:
            if _is_cached_search_expired(e) and attempt < 2:
                time.sleep(0.3 * (attempt + 1))
                continue
            logger.warning('count(%s) fallito: %s', api_folder, e)
            return 0
        except Exception as e:
            logger.warning('count(%s) fallito: %s', api_folder, e)
            return 0
    return 0


def precount(client: WebClient, archives: list[str], workers: int,
             stop_event: threading.Event, logger: logging.Logger,
             progress: Progress, folder_include: list[re.Pattern],
             folder_exclude: list[re.Pattern],
             years: set = None, months: set = None,
             date_intervals=None) -> int:
    """Count messages to download up front, so the progress bar has a fixed
    total. Enumerates folders, then counts them in parallel (cache-safe cap).

    Se il filtro data è attivo, il conteggio è già RIFERITO al filtro: la barra
    parte col totale del periodo, non con quello dell'intera cartella."""
    years = years or set()
    months = months or set()
    folder_list: list[tuple[str, str]] = []
    for archive in archives:
        if stop_event.is_set():
            break
        try:
            folders = client.list_all_folders(archive)
        except AuthExpired:
            raise
        except Exception as e:
            logger.error('precount: enum %s fallita: %s', archive, e)
            continue
        if folder_include:
            folders = [f for f in folders
                       if any(r.search(f) for r in folder_include)]
        if folder_exclude:
            folders = [f for f in folders
                       if not any(r.search(f) for r in folder_exclude)]
        for f in folders:
            folder_list.append((archive, f))
    progress.update(total_folders=len(folder_list))
    logger.info('Pre-conteggio: %d cartelle da contare', len(folder_list))

    grand = 0
    pool_workers = max(1, min(workers, 8))  # search cache saturates over ~8
    with ThreadPoolExecutor(max_workers=pool_workers,
                            thread_name_prefix='cnt') as pool:
        futs = {pool.submit(count_folder, client, a, f, logger,
                            years, months, date_intervals): (a, f)
                for a, f in folder_list}
        for fut in as_completed(futs):
            if stop_event.is_set():
                break
            try:
                c = fut.result()
            except AuthExpired:
                stop_event.set()
                raise
            except Exception:
                c = 0
            grand += c
            progress.inc(total_msgs=c)
    logger.info('Pre-conteggio completato: %d messaggi totali', grand)
    return grand


def export_folder(client: WebClient, archive: str, folder_path: str,
                  output_root: Path, state: WebApiStateDB, progress: Progress,
                  cfg: dict, stop_event: threading.Event, logger: logging.Logger,
                  download_pool: ThreadPoolExecutor | None = None,
                  page_size: int = 300):
    """
    Esporta tutte le mail di una cartella tramite search + download paralleli.

    Se `download_pool` è fornito, lo riusa per parallelizzare i download.
    Backpressure: massimo workers*4 future in-flight contemporanee.
    """
    if stop_event.is_set():
        return

    api_folder = f'{archive}/{folder_path}' if folder_path else archive

    progress.update(current_folder=api_folder)
    logger.info(f'Inizio cartella: {api_folder!r}')

    years: set[int] = cfg.get('years') or set()
    months: set[int] = cfg.get('months') or set()
    # Intervalli di data pre-calcolati in main (anni/mesi/range espliciti). None
    # = filtro non esprimibile a intervalli (soli mesi) o nessun filtro.
    date_intervals = cfg.get('date_intervals')
    if date_intervals is None:
        date_intervals = _build_date_intervals(years, months)

    # Crea+polla+count con retry su search expired
    search_id = None
    total_all = 0   # count COMPLETO della cartella -> bound della paginazione
    total = 0       # count RIFERITO al filtro data -> barra + DB
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            search_id = client.create_search(folder=api_folder, recursive=False)
            client.wait_search_done(search_id)
            # Count autoritativo via /results (foundMessageCount dal polling
            # può essere 0 anche con messaggi presenti).
            total_all = client.get_search_count(search_id)
            # Count riferito al filtro: calcolato lato client sui risultati
            # ordinati per data (la search di MailStore non accetta filtri data
            # lato server). Senza filtri -> total_all.
            total = folder_filtered_count(client, search_id, total_all,
                                          years, months, logger,
                                          date_intervals=date_intervals)
            break
        except AuthExpired:
            raise
        except ApiError as e:
            last_err = e
            search_id = None
            if _is_cached_search_expired(e) and attempt < 2:
                time.sleep(0.3 * (attempt + 1))
                continue
            break
        except Exception as e:
            last_err = e
            search_id = None
            break
    if search_id is None:
        logger.error(f'Search create/wait fallita per {api_folder!r}: {last_err}')
        return

    # folder_counts registra il count RIFERITO al filtro: così --reconcile
    # confronta mele con mele (atteso-filtrato vs esportato).
    state.record_folder_count(archive, api_folder, total)

    if total == 0:
        if total_all:
            logger.info(f'Nessun messaggio nel filtro anno/mese: {api_folder!r} '
                        f'({total_all} totali in cartella)')
        else:
            logger.info(f'Cartella vuota: {api_folder!r}')
        progress.inc(done_folders=1)
        return

    already = state.get_exported_keys_for_folder(archive, api_folder)
    # Set globale di gid/mid da saltare (popolato da main via cfg)
    excluded: set[str] = cfg.get('excluded_keys') or set()
    # NB: i messaggi GIÀ esportati (resume) NON vengono accreditati in blocco
    # qui. `already` contiene TUTTO lo storico della cartella, anche fuori dal
    # filtro data: accreditarlo tutto come 'done' gonfiava la barra oltre il
    # 100% (total è solo la finestra). Vengono invece contati uno per uno
    # DURANTE la scansione, solo se ricadono nella finestra (vedi sotto).
    if not cfg.get('known_total'):
        progress.inc(total_msgs=total)

    # Determina parallelismo
    workers = cfg.get('workers', 16)
    max_inflight = max(workers * 4, 32)
    use_pool = download_pool is not None

    pending: list = []  # list[Future]
    # Contatori PER-CARTELLA (per il log di riepilogo finale).
    f_dispatched = 0    # download avviati per questa cartella
    f_resume = 0        # già esportati e dentro la finestra (resume)
    f_skip_excluded = 0
    f_skip_filter = 0
    f_failed = 0

    def _drain_completed(block: bool = False):
        """Drena le future completate, gestendo eccezioni + propagazione AuthExpired."""
        nonlocal pending, f_failed
        still: list = []
        for fut in pending:
            if fut.done() or block:
                try:
                    fut.result(timeout=None if block else 0)
                except AuthExpired:
                    stop_event.set()
                    raise
                except Exception as ex:
                    logger.error(f'Download fallito in {api_folder!r}: {ex}')
                    progress.inc(failed_msgs=1)
                    f_failed += 1
            else:
                still.append(fut)
        pending = still

    def _drain_one():
        """Aspetta il completamento di almeno una future pendente."""
        nonlocal pending, f_failed
        if not pending:
            return
        from concurrent.futures import wait, FIRST_COMPLETED
        done, _not_done = wait(pending, return_when=FIRST_COMPLETED)
        still: list = []
        for fut in pending:
            if fut in done:
                try:
                    fut.result()
                except AuthExpired:
                    stop_event.set()
                    raise
                except Exception as ex:
                    logger.error(f'Download fallito in {api_folder!r}: {ex}')
                    progress.inc(failed_msgs=1)
                    f_failed += 1
            else:
                still.append(fut)
        pending = still

    # Intervalli di INDICE da scaricare. Con un filtro data esprimibile a
    # intervalli (anni / anno+mese / range espliciti) saltiamo DIRETTAMENTE alle
    # finestre via ricerca binaria sui risultati ordinati per data: scarichiamo
    # SOLO quel blocco, senza scorrere/analizzare i messaggi fuori periodo.
    # Negli altri casi (nessun filtro, o soli mesi) si scorre tutta la cartella.
    item_month_filter = False
    if date_intervals:
        _dtcache: dict = {}

        def _dt_at(i: int):
            if i in _dtcache:
                return _dtcache[i]
            try:
                r = client.get_search_results(search_id, i, 1)
                its = r.get('searchResultItems') or []
                d = _item_dt(its[0]) if its else None
            except Exception:
                d = None
            _dtcache[i] = d
            return d

        scan_ranges = []
        for lo, hi in date_intervals:
            s, e = _span_in_sorted(total_all, lo, hi, _dt_at)
            if e > s:
                scan_ranges.append((s, e))
        logger.info('[FOLDER] %r: filtro data -> %d finestra/e su %d totali '
                    '(scarico diretto, nessuna scansione completa)',
                    api_folder, len(scan_ranges), total_all)
    else:
        scan_ranges = [(0, total_all)]
        item_month_filter = bool(months)  # soli mesi: filtro per-item

    def _fetch_page(idx: int, count: int):
        """get_search_results con retry su search-cache scaduta (ricrea)."""
        nonlocal search_id
        for attempt in range(3):
            try:
                return client.get_search_results(search_id, idx, count)
            except AuthExpired:
                raise
            except ApiError as e:
                if _is_cached_search_expired(e) and attempt < 2:
                    logger.warning(f'Search cache scaduta per {api_folder!r}, '
                                   f'ricreo (attempt {attempt + 1}/3)')
                    try:
                        search_id = client.create_search(folder=api_folder,
                                                          recursive=False)
                        client.wait_search_done(search_id)
                    except Exception as recreate_err:
                        logger.error(f'Ricreazione search fallita: {recreate_err}')
                        return None
                    continue
                logger.error(f'get_search_results({idx}) fallito per '
                             f'{api_folder!r}: {e}')
                return None
        return None

    try:
        for r_start, r_end in scan_ranges:
            start = r_start
            while start < r_end and not stop_event.is_set():
                res = _fetch_page(start, min(page_size, r_end - start))
                if res is None:
                    break
                items = res.get('searchResultItems') or []
                if not items:
                    break

                for item in items:
                    if stop_event.is_set():
                        break
                    gid = item.get('gid')
                    mid = item.get('mid')
                    if gid is None or mid is None:
                        continue
                    key = f'{gid}/{mid}'
                    # Filtro mese per-item SOLO nel caso "soli mesi" (non
                    # esprimibile a intervalli). Negli span da date_intervals i
                    # messaggi sono già tutti nel periodo: nessuna analisi.
                    # Va PRIMA del resume, così non contiamo come 'done' i
                    # già-esportati che non rientrano nel filtro.
                    if item_month_filter:
                        _yr, mo = _item_year_month(item)
                        if mo not in months:
                            progress.inc(skip_filter=1)
                            f_skip_filter += 1
                            continue
                    if key in already:
                        # Già esportato in un run precedente e DENTRO la finestra:
                        # conta come fatto (riempie la barra) ma non riscaricare.
                        progress.inc(done_msgs=1, skipped_msgs=1, skip_resume=1)
                        f_resume += 1
                        continue
                    if excluded and key in excluded:
                        # gid/mid in skip-list (--exclude-failed/--exclude-from)
                        progress.inc(skipped_msgs=1, skip_excluded=1)
                        f_skip_excluded += 1
                        continue

                    f_dispatched += 1
                    if use_pool:
                        # Backpressure: se troppi in volo, aspetta che si liberi
                        while len(pending) >= max_inflight \
                                and not stop_event.is_set():
                            _drain_one()
                        fut = download_pool.submit(
                            download_and_save, client, item, archive,
                            output_root, state, progress, cfg, logger)
                        pending.append(fut)
                    else:
                        # Modalità sequenziale (fallback)
                        try:
                            download_and_save(client, item, archive,
                                              output_root, state, progress,
                                              cfg, logger)
                        except AuthExpired:
                            raise
                        except Exception as ex:
                            logger.error(f'Download {key} fallito: {ex}')
                            progress.inc(failed_msgs=1)
                            f_failed += 1

                start += page_size
            if stop_event.is_set():
                break

        # Aspetta tutti i pending della cartella prima di passare alla prossima
        if use_pool:
            _drain_completed(block=True)
    finally:
        # In caso di interruzione, drena comunque le future in coda
        if use_pool and pending:
            _drain_completed(block=True)

    progress.inc(done_folders=1)
    f_ok = max(0, f_dispatched - f_failed)
    logger.info('[FOLDER] %r COMPLETATA: scaricati %d, già presenti %d, '
                'esclusi-filtro %d, falliti %d  (nel periodo: %d / cartella: %d)',
                api_folder, f_ok, f_resume, f_skip_filter, f_failed,
                total, total_all)


_TMP_WRITE_BACKOFF = (0.05, 0.1, 0.2, 0.4, 0.8)


# Pattern del filename: ..._YYYYMMDD_HHMMSS_HASH8.eml.tmp
# I nomi .tmp sono `{subject}_{YYYYMMDD}_{HHMMSS}_{hash8}.eml.tmp` e, dai run
# con scrittura atomica a nome univoco, `..._{hash8}.{token}.eml.tmp` (token =
# pid-rand): il gruppo opzionale (?:\.[A-Za-z0-9-]+)? assorbe quel token.
_TMP_DATE_RE = re.compile(
    r'_(\d{8})_(\d{6})_[a-f0-9]{8}(?:\.[A-Za-z0-9-]+)?\.eml\.tmp$')


def _item_year_month(item: dict) -> tuple[int | None, int | None]:
    """(year, month) from a search-result item's date (ISO 8601). (None, None)
    if missing/unparsable — such messages are treated as non-matching by filters."""
    ds = item.get('date')
    if not ds:
        return None, None
    try:
        dt = datetime.fromisoformat(ds.replace('Z', '+00:00'))
        return dt.year, dt.month
    except (ValueError, AttributeError):
        return None, None


def _parse_email_date_from_tmp_name(name: str) -> datetime | None:
    """Estrae la email date dal nome file .tmp. None se non parsabile."""
    m = _TMP_DATE_RE.search(name)
    if not m:
        return None
    ymd, hms = m.group(1), m.group(2)
    if ymd == '00000000':  # placeholder per email senza Date header
        return None
    try:
        return datetime.strptime(ymd + hms, '%Y%m%d%H%M%S')
    except ValueError:
        return None


def _scan_orphan_tmp(root: Path, json_out: Path | None = None) -> int:
    """Dry-run: list all *.eml.tmp orphan files under root. Returns count.

    Prints a human-readable table to stdout and, if json_out is set, writes
    a JSON report with full paths. No filesystem modifications.
    """
    items: list[dict] = []
    total_bytes = 0
    email_dates: list[datetime] = []
    mtimes: list[datetime] = []
    parsed_failed = 0
    for p in sorted(root.rglob('*.eml.tmp')):
        try:
            st = p.stat()
        except OSError:
            continue
        mtime_dt = datetime.fromtimestamp(st.st_mtime)
        email_dt = _parse_email_date_from_tmp_name(p.name)
        if email_dt is None:
            parsed_failed += 1
        else:
            email_dates.append(email_dt)
        mtimes.append(mtime_dt)
        items.append({
            'path': str(p),
            'size': st.st_size,
            'mtime': mtime_dt.isoformat(timespec='seconds'),
            'email_date': email_dt.isoformat(timespec='seconds') if email_dt else None,
        })
        total_bytes += st.st_size

    if not items:
        print(f'Nessun .eml.tmp orfano sotto {root}')
        return 0

    def _fmt(dt: datetime | None) -> str:
        return dt.isoformat(timespec='seconds') if dt else 'n/a'

    email_min = min(email_dates) if email_dates else None
    email_max = max(email_dates) if email_dates else None
    mtime_min = min(mtimes) if mtimes else None
    mtime_max = max(mtimes) if mtimes else None

    print(f'Trovati {len(items)} .eml.tmp orfani sotto {root}\n')
    print(f'{"MTIME":<19}  {"SIZE":>10}  PATH')
    print('-' * 80)
    for it in items:
        print(f'{it["mtime"]:<19}  {it["size"]:>10}  {it["path"]}')
    print('-' * 80)
    print(f'\n=== RIEPILOGO ===')
    print(f'File .tmp orfani:    {len(items):,}')
    print(f'Dimensione totale:   {total_bytes:,} byte '
          f'({total_bytes / 1024 / 1024:.2f} MB)')
    print(f'Email date  - prima: {_fmt(email_min)}')
    print(f'              ultima: {_fmt(email_max)}')
    print(f'Mtime file  - prima: {_fmt(mtime_min)}')
    print(f'              ultima: {_fmt(mtime_max)}')
    if parsed_failed:
        print(f'(date email non parsabili da {parsed_failed} nomi file)')

    if json_out is not None:
        json_out = json_out.expanduser().resolve()
        with open(json_out, 'w', encoding='utf-8') as f:
            json.dump({
                'root': str(root),
                'scanned_at': datetime.now().isoformat(timespec='seconds'),
                'count': len(items),
                'total_bytes': total_bytes,
                'email_date_min': _fmt(email_min) if email_min else None,
                'email_date_max': _fmt(email_max) if email_max else None,
                'mtime_min': _fmt(mtime_min) if mtime_min else None,
                'mtime_max': _fmt(mtime_max) if mtime_max else None,
                'email_date_unparsed_count': parsed_failed,
                'files': items,
            }, f, indent=2, ensure_ascii=False)
        print(f'\nReport JSON salvato: {json_out}')

    return len(items)


def _dump_failed_messages(state: WebApiStateDB, json_out: Path | None) -> int:
    """Dumpa failed_messages in JSON (stdout o file) con stats. Ritorna il count."""
    rows = state.all_failed()
    stats = state.failed_stats()

    # Calcolo data min/max dalle email_date parsabili
    email_dates: list[str] = []
    for r in rows:
        ed = r.get('email_date') or ''
        if ed:
            email_dates.append(ed[:19])  # tronca ai secondi
    email_min = min(email_dates) if email_dates else None
    email_max = max(email_dates) if email_dates else None

    report = {
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'count': stats['count'],
        'permanent': stats['permanent'],
        'transient': stats['transient'],
        'email_date_min': email_min,
        'email_date_max': email_max,
        'by_error_type': stats['by_error_type'],
        'by_status': stats['by_status'],
        'by_archive': stats['by_archive'],
        'messages': rows,
    }

    def _print_summary():
        print(f'  Messaggi falliti:   {stats["count"]:,}')
        print(f'    • permanenti:     {stats["permanent"]:,} '
              f'(corrotti lato MailStore, retry inutile)')
        print(f'    • transitori:     {stats["transient"]:,} '
              f'(rete/IncompleteRead/500 temporaneo, recuperabili con --retry-failed)')
        if email_min and email_max:
            print(f'  Email date min/max: {email_min}  /  {email_max}')
        if stats['by_status']:
            print('  Per status HTTP (0 = errore di rete/non-HTTP):')
            for e in stats['by_status']:
                print(f'    {e["count"]:>6}  HTTP {e["status"]}')
        if stats['by_error_type']:
            print('  Per tipo errore:')
            for e in stats['by_error_type']:
                print(f'    {e["count"]:>6}  {e["type"]}')
        if stats['by_archive']:
            print('  Per archivio:')
            for e in stats['by_archive']:
                print(f'    {e["count"]:>6}  {e["archive"]}')

    if json_out is not None:
        json_out = json_out.expanduser().resolve()
        with open(json_out, 'w', encoding='utf-8') as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
        print(f'Report salvato: {json_out}')
        _print_summary()
    else:
        # Senza file: stampiamo PRIMA un riepilogo leggibile (utile nella GUI),
        # poi il JSON completo su stdout per gli script.
        print('=' * 60)
        print('MESSAGGI FALLITI (failed_messages)')
        print('=' * 60)
        _print_summary()
        print('-' * 60)
        json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write('\n')

    return stats['count']


def reset_state_db(output_root: Path):
    """Azzera lo state.db della cartella di output facendo PRIMA un backup.

    Fa una copia timestampata (state.db.bak-YYYYMMDD_HHMMSS) e poi rimuove
    state.db e i file WAL/SHM associati. NON tocca i .eml già esportati.
    Ritorna il Path del backup, o None se non c'era nessuno state.db.
    """
    state_dir = output_root / '.mailstore_webapi_export'
    db = state_dir / 'state.db'
    if not db.exists():
        return None
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    backup = state_dir / f'state.db.bak-{ts}'
    shutil.copy2(db, backup)  # backup PRIMA di cancellare (sempre recuperabile)
    for suffix in ('', '-wal', '-shm'):
        p = state_dir / f'state.db{suffix}'
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
    return backup


def _load_excluded_from_json(path: Path) -> set[str]:
    """Carica un set di api_key "gid/mid" da un JSON nel formato di --list-failed.

    Accetta sia il formato esteso ({"messages": [{"gid":..,"mid":..,...}]}) sia
    una lista piatta di {"gid","mid"} o una lista di stringhe "gid/mid".
    """
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    keys: set[str] = set()
    items = data.get('messages') if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError(f'Formato non riconosciuto in {path}')
    for it in items:
        if isinstance(it, str) and '/' in it:
            keys.add(it)
        elif isinstance(it, dict) and 'gid' in it and 'mid' in it:
            keys.add(f"{it['gid']}/{it['mid']}")
    return keys


def _cleanup_orphan_tmp(root: Path, logger: logging.Logger) -> None:
    """Best-effort: remove leftover *.eml.tmp orphan files under root.

    Crashed previous runs leave .tmp behind; deleting them up-front prevents
    spurious "skip orfano" warnings during the new run. Failures (locked by
    AV/sync) are logged but non-fatal — those files will be skipped later.
    """
    deleted = 0
    failed = 0
    try:
        for p in root.rglob('*.eml.tmp'):
            try:
                p.unlink()
                deleted += 1
            except OSError as e:
                failed += 1
                logger.debug('Cleanup: impossibile eliminare %s (errno=%s)',
                             p, e.errno)
    except OSError as e:
        logger.warning('Cleanup .tmp interrotto: %s', e)
    if deleted or failed:
        logger.info('Cleanup .tmp orfani: eliminati=%d, falliti=%d',
                    deleted, failed)


def _format_oserror(e: OSError) -> str:
    """Stringa diagnostica compatta di un OSError, con WinError su Windows.

    Esempi: 'WinError 32 (file in uso) [C:\\...\\x.eml.tmp]',
            'errno 13 EACCES Permission denied [/Volumes/.../x.eml.tmp]'.
    Pensata per i log: rende ovvio se è un lock AV/sync (Win 32/5) o permessi.
    """
    parts: list[str] = []
    winerr = getattr(e, 'winerror', None)
    if winerr is not None:
        hint = {5: 'accesso negato', 32: 'file in uso (lock AV/sync?)',
                33: 'lock su porzione di file'}.get(winerr, '')
        parts.append(f'WinError {winerr}' + (f' ({hint})' if hint else ''))
    if getattr(e, 'errno', None) is not None:
        import errno as _errno
        name = _errno.errorcode.get(e.errno, '')
        parts.append(f'errno {e.errno}{(" " + name) if name else ""}')
    if getattr(e, 'strerror', None):
        parts.append(str(e.strerror))
    s = ' '.join(parts) if parts else str(e)
    fn = getattr(e, 'filename', None)
    if fn:
        s += f' [{fn}]'
    return s


def _atomic_write_with_retry(tmp: Path, target: Path, raw: bytes,
                             logger: logging.Logger) -> int:
    """Write raw to tmp + fsync + rename to target, with retry on transient OSError.

    On Windows, antivirus realtime scan and sync agents (Defender, OneDrive)
    hold brief locks on newly-created files. With many concurrent workers writing
    to one directory this surfaces as EACCES on open() or os.replace().
    Returns number of retries needed (0 = first attempt succeeded).

    Logging (tutto marcato [WRITE] per essere greppabile):
      - successo dopo >=1 retry -> INFO (mostra che un lock transitorio è stato
        superato, con quanti tentativi sono serviti);
      - fallimento definitivo   -> ERROR con WinError/errno e path completo;
      - i singoli retry          -> DEBUG (per non inondare il log).
    """
    max_retries = len(_TMP_WRITE_BACKOFF)
    for attempt in range(max_retries + 1):
        try:
            with open(tmp, 'wb') as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
            if attempt:
                logger.info('[WRITE] OK dopo %d retry (lock transitorio '
                            'superato): %s', attempt, target.name)
            return attempt
        except OSError as e:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt < max_retries:
                logger.debug('[WRITE] retry %d/%d -> %s',
                             attempt + 1, max_retries, _format_oserror(e))
                # jitter: spalma le retry di N worker simultanei
                time.sleep(_TMP_WRITE_BACKOFF[attempt] + random.uniform(0, 0.02))
                continue
            logger.error('[WRITE] FALLITA dopo %d retry (probabile lock '
                         'persistente AV/sync su Windows) -> %s',
                         max_retries, _format_oserror(e))
            raise
    return max_retries


class WriteFailureGuard:
    """Circuit breaker per i fallimenti di SCRITTURA consecutivi.

    Quando la destinazione viene bloccata (antivirus/ransomware-protection, disco
    esterno che va read-only o si disconnette, share di rete che cade...) ogni
    scrittura fallisce all'infinito. Invece di macinare migliaia di errori, dopo
    `threshold` fallimenti di scrittura CONSECUTIVI (un successo azzera il
    contatore) fermiamo l'export con un messaggio chiaro. threshold<=0 = disabilitato.
    """

    def __init__(self, threshold: int, stop_event: threading.Event,
                 logger: logging.Logger):
        self.threshold = max(0, int(threshold))
        self.stop_event = stop_event
        self.logger = logger
        self._lock = threading.Lock()
        self._consec = 0
        self.total = 0
        self.tripped = False

    def record_success(self) -> None:
        if self.threshold <= 0:
            return
        with self._lock:
            self._consec = 0

    def record_write_failure(self, err: Exception) -> None:
        if self.threshold <= 0:
            return
        with self._lock:
            self._consec += 1
            self.total += 1
            if self._consec >= self.threshold and not self.tripped:
                self.tripped = True
                self.stop_event.set()
                msg = (f'{self.threshold} scritture fallite di fila: la cartella '
                       f'di output è bloccata. Interrompo. Causa tipica su '
                       f'Windows: antivirus/ransomware-protection, oppure un '
                       f'disco esterno andato in sola-lettura o disconnesso. '
                       f'Ultimo errore: {_format_oserror(err) if isinstance(err, OSError) else err}')
                self.logger.error('[WRITE] CIRCUIT-BREAKER: %s', msg)
                print(f'\n{sym("✗", "X")}  {msg}\n', file=sys.stderr)


def download_and_save(client: WebClient, item: dict, archive: str,
                      output_root: Path, state: WebApiStateDB,
                      progress: Progress, cfg: dict, logger: logging.Logger):
    """Scarica un singolo messaggio e lo salva atomicamente.

    In caso di fallimento definitivo, registra (gid, mid) in failed_messages
    prima di rilanciare, così il prossimo run con --exclude-failed lo skippa.
    """
    gid = item['gid']
    mid = item['mid']
    folder = item.get('folder') or f'{archive}/_unknown'
    try:
        _do_download_and_save(client, item, archive, gid, mid, folder,
                              output_root, state, progress, cfg, logger)
    except AuthExpired:
        raise
    except Exception as e:
        try:
            subject = decode_subject(item.get('subject') or '') or ''
            email_date = item.get('date') or ''
            status = getattr(e, 'status', 0) or 0
            state.mark_api_failed(gid, mid, archive, folder,
                                  subject, email_date,
                                  type(e).__name__, str(e)[:500],
                                  status=status)
        except Exception as db_err:
            logger.error('mark_api_failed fallito per %s/%s: %s',
                         gid, mid, db_err)
        # Circuit breaker: i fallimenti di SCRITTURA sono OSError (EACCES,
        # WinError, ENOSPC...). Gli errori di rete/API non contano qui.
        guard = cfg.get('write_guard')
        if guard is not None and isinstance(e, OSError):
            guard.record_write_failure(e)
        raise


def _do_download_and_save(client: WebClient, item: dict, archive: str,
                          gid: int, mid: int, folder: str,
                          output_root: Path, state: WebApiStateDB,
                          progress: Progress, cfg: dict,
                          logger: logging.Logger) -> None:
    """Body interno di download_and_save (refactor per error handling pulito)."""
    raw = client.download_message(gid, mid)
    if not raw:
        raise RuntimeError('download_message ha restituito body vuoto')

    msg_hash = hashlib.sha256(raw).hexdigest()

    # Parse minimale headers per filename + dedup
    try:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        date_header = msg.get('Date', '')
        subject_raw = msg.get('Subject', '')
        message_id = (msg.get('Message-ID') or '').strip()
    except Exception:
        date_header = ''
        subject_raw = item.get('subject') or ''
        message_id = ''

    # Dedup via Message-ID (opzionale): skippa la scrittura ma marca nel DB
    # così il resume non riprocessa lo stesso (gid, mid).
    if cfg.get('dedup_message_id') and message_id and \
            state.has_api_message_id(message_id):
        state.mark_api_exported(gid, mid, archive, folder, msg_hash,
                                filename='(dup-skipped)', size=len(raw),
                                message_id=message_id)
        progress.inc(skipped_msgs=1, skip_dedup=1)
        return

    subject = decode_subject(subject_raw) or item.get('subject') or ''
    date_dt = parse_imap_date(date_header)
    if date_dt is None:
        # fallback: usa il campo date dal JSON dell'API
        date_str = item.get('date')
        if date_str:
            try:
                # ISO 8601 con Z finale
                date_dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            except ValueError:
                date_dt = None

    filename = build_filename(date_dt, subject, msg_hash)

    # Una sola sottocartella per archivio (es. "li - liquidatori/").
    # Le sotto-cartelle IMAP interne dell'archivio restano flat al suo interno.
    local_folder = output_root / sanitize_component(archive)
    # Optional: split into per-year subfolders inside the archive, based on the
    # message Date header (e.g. "li - liquidatori/2023/"). Undated mail -> "0000".
    if cfg.get('split_by_year'):
        year_dir = f'{date_dt.year:04d}' if date_dt is not None else '0000'
        local_folder = local_folder / year_dir
    local_folder.mkdir(parents=True, exist_ok=True)

    target = local_folder / filename
    if target.exists():
        n = 1
        while True:
            alt = local_folder / f'{target.stem}_{n}.eml'
            if not alt.exists():
                target = alt
                break
            n += 1
            if n > 1000:
                raise RuntimeError(f'Troppe collisioni per {filename}')

    # Nome .tmp UNIVOCO (pid + random a 32 bit). Motivo: su destinazioni che
    # bloccano i file (disco esterno con ownership, AV, sync, share di rete) un
    # .tmp lockato può sopravvivere a un fallimento di scrittura. Con un nome
    # univoco quell'orfano non potrà MAI coincidere col .tmp di un tentativo
    # futuro: niente più email bloccate "per sempre" nel limbo. Se la scrittura
    # fallisce davvero, l'eccezione risale e l'email finisce in failed_messages
    # (recuperabile con --retry-failed). Gli orfani sono pura spazzatura,
    # ripulita all'avvio (_cleanup_orphan_tmp) e ispezionabile con --scan-tmp.
    token = f'{os.getpid()}-{random.getrandbits(32):08x}'
    tmp = target.parent / f'{target.stem}.{token}.eml.tmp'
    _atomic_write_with_retry(tmp, target, raw, logger)
    # Scrittura riuscita: azzera il contatore del circuit breaker.
    guard = cfg.get('write_guard')
    if guard is not None:
        guard.record_success()

    state.mark_api_exported(gid, mid, archive, folder, msg_hash,
                            filename=target.name,
                            size=len(raw),
                            message_id=message_id)
    progress.inc(done_msgs=1, bytes_written=len(raw))


# ============================================================
# BENCHMARK MODE
# ============================================================

def _pick_benchmark_folder(client: WebClient, archives: list[str],
                           min_messages: int, logger: logging.Logger
                           ) -> tuple[str, str, int]:
    """Cerca la prima cartella (archive, folder, total) con >= min_messages.

    Scansiona gli archivi nell'ordine fornito, prendendo la prima cartella
    grande abbastanza. Restituisce (archive, folder_full_path, total).
    """
    for archive in archives:
        try:
            folders = client.list_all_folders(archive)
        except Exception as e:
            logger.warning(f'list_all_folders({archive!r}) fallita: {e}')
            continue
        for fp in folders:
            api_folder = f'{archive}/{fp}'
            try:
                sid = client.create_search(folder=api_folder, recursive=False)
                client.wait_search_done(sid, timeout=120)
                total = client.get_search_count(sid)
            except Exception as e:
                logger.warning(f'count({api_folder!r}) fallita: {e}')
                continue
            if total >= min_messages:
                return archive, fp, total
    raise RuntimeError(f'Nessuna cartella con almeno {min_messages} messaggi '
                       f'tra gli archivi forniti.')


def run_benchmark(client: WebClient, archive: str, folder_path: str,
                  samples: int, worker_counts: list[int],
                  json_path: Path, logger: logging.Logger) -> dict:
    """
    Misura msg/s e MB/s al variare del numero di worker per download.

    Scarica `samples` messaggi della cartella indicata, ripetutamente con
    diversi worker count. I .eml NON vengono scritti su disco — solo
    misurazione throughput puro lato download.
    """
    api_folder = f'{archive}/{folder_path}' if folder_path else archive
    print()
    print('=' * 70)
    print('BENCHMARK WORKER COUNT')
    print('=' * 70)
    print(f'Cartella di test:  {api_folder}')
    print(f'Campioni:          {samples}')
    print(f'Worker counts:     {worker_counts}')
    print()

    # Crea la search e recupera la lista (gid, mid)
    print('Preparo la lista di messaggi...')
    sid = client.create_search(folder=api_folder, recursive=False)
    client.wait_search_done(sid, timeout=600)
    total = client.get_search_count(sid)
    if total < samples:
        print(f'  La cartella ha solo {total} messaggi (richiesti {samples}). '
              f'Uso {total}.')
        samples = total
    if samples == 0:
        raise RuntimeError(f'La cartella {api_folder!r} è vuota.')

    res = client.get_search_results(sid, 0, samples)
    items = [(it['gid'], it['mid']) for it in res.get('searchResultItems', [])
             if it.get('gid') is not None and it.get('mid') is not None]
    if not items:
        raise RuntimeError('Nessun messaggio recuperato dalla search.')
    print(f'  Pronti {len(items)} messaggi per il benchmark.')
    print()

    # Warmup (no measurement): scalda TLS+keepalive con pochi download
    print('Warmup (2 download)...')
    for gid, mid in items[:2]:
        try:
            client.download_message(gid, mid)
        except Exception as e:
            logger.warning(f'Warmup ha fallito: {e}')
    print()

    # Header tabella
    print(f'{"Workers":>8}  {"Tempo":>7}  {"OK":>5}  {"Fail":>5}  '
          f'{"msg/s":>8}  {"MB/s":>7}  {"Latency p50/p95 ms":>20}')
    print('-' * 80)

    results: list[dict] = []
    for w in worker_counts:
        # Reset del download — usa una copia degli items
        latencies: list[float] = []
        lat_lock = threading.Lock()

        def _dl(gm):
            t1 = time.time()
            try:
                body = client.download_message(*gm)
                lat = time.time() - t1
                with lat_lock:
                    latencies.append(lat)
                return len(body)
            except Exception:
                return -1

        t0 = time.time()
        ok = 0
        fail = 0
        total_bytes = 0
        with ThreadPoolExecutor(max_workers=w,
                                 thread_name_prefix=f'bench{w}') as pool:
            futures = [pool.submit(_dl, gm) for gm in items]
            for fut in as_completed(futures):
                try:
                    size = fut.result()
                except Exception:
                    size = -1
                if size >= 0:
                    ok += 1
                    total_bytes += size
                else:
                    fail += 1
        elapsed = time.time() - t0
        msg_per_s = ok / elapsed if elapsed else 0
        mb_per_s = (total_bytes / (1024 * 1024)) / elapsed if elapsed else 0
        p50 = p95 = 0.0
        if latencies:
            ls = sorted(latencies)
            p50 = ls[len(ls) // 2] * 1000
            p95 = ls[min(len(ls) - 1, int(len(ls) * 0.95))] * 1000
        results.append({
            'workers': w, 'samples': len(items), 'ok': ok, 'fail': fail,
            'elapsed_s': round(elapsed, 2),
            'msg_per_s': round(msg_per_s, 2),
            'mb_per_s': round(mb_per_s, 2),
            'latency_p50_ms': round(p50, 1),
            'latency_p95_ms': round(p95, 1),
        })
        print(f'{w:>8}  {elapsed:>6.2f}s  {ok:>5}  {fail:>5}  '
              f'{msg_per_s:>8.1f}  {mb_per_s:>7.2f}  '
              f'{p50:>9.0f} / {p95:>6.0f}')

    print()
    print('-' * 80)

    # Trova ottimo: massimo msg/s con fail rate < 5%
    valid = [r for r in results if r['samples'] > 0
             and r['fail'] / r['samples'] < 0.05]
    if valid:
        best = max(valid, key=lambda r: r['msg_per_s'])
        # Cerca anche un "sweet spot": il più piccolo worker count che dà
        # almeno il 90% del massimo (di solito più stabile).
        threshold = best['msg_per_s'] * 0.9
        sweet = next((r for r in valid if r['msg_per_s'] >= threshold), best)
        print(f'{sym("✓","OK")} Picco assoluto:  {best["workers"]:>4} worker '
              f'→ {best["msg_per_s"]:.1f} msg/s, {best["mb_per_s"]:.2f} MB/s')
        print(f'{sym("✓","OK")} Sweet spot 90%:  {sweet["workers"]:>4} worker '
              f'→ {sweet["msg_per_s"]:.1f} msg/s, {sweet["mb_per_s"]:.2f} MB/s '
              f'(consigliato: meno worker, throughput simile, meno carico server)')
    else:
        best = None
        sweet = None
        print(f'{sym("⚠","!")} Nessun risultato valido (troppi errori).')

    summary = {
        'benchmarked_at': datetime.now(timezone.utc).isoformat(),
        'host': client.base_url,
        'archive': archive,
        'folder': folder_path,
        'samples': samples,
        'results': results,
        'optimum_peak': best,
        'optimum_sweet': sweet,
    }
    json_path.parent.mkdir(parents=True, exist_ok=True)
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print()
    print(f'Risultati salvati in: {json_path}')
    return summary


# ============================================================
# ANALYZE-ONLY MODE
# ============================================================

def _is_cached_search_expired(err: Exception) -> bool:
    """True se l'errore è 'search cache scaduta' lato MailStore."""
    if not isinstance(err, ApiError):
        return False
    msg = (err.message or '').lower()
    return err.status == 500 and 'cached search' in msg


def _is_permanent_failure(status: int, error_type: str, error_msg: str) -> bool:
    """True se il fallimento è verosimilmente PERMANENTE (ritentare non aiuta).

    Caso tipico: HTTP 500 "The message could not be entirely retrieved from the
    archive" = messaggio corrotto/illeggibile nello storage di MailStore stesso.
    Gli errori di rete (status 0), IncompleteRead e i 502/503/504 sono invece
    transitori: vale la pena ritentarli (vedi --retry-failed).
    """
    # Il segnale primario è il TESTO del messaggio (specifico e affidabile anche
    # su righe legacy salvate prima della colonna status, dove status=0).
    msg = (error_msg or '').lower()
    if ('could not be entirely retrieved' in msg
            or 'not be retrieved from the archive' in msg):
        return True
    return False


def analyze_folder(client: WebClient, archive: str, folder_path: str,
                   logger: logging.Logger,
                   max_retries: int = 3) -> tuple[str, int]:
    """Conta i messaggi di una cartella SENZA scaricarli.

    Retry automatico se MailStore espelle la search dalla cache (500).
    Usa get_search_count() (via /results) per il valore autoritativo.
    """
    api_folder = f'{archive}/{folder_path}' if folder_path else archive
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            sid = client.create_search(folder=api_folder, recursive=False)
            client.wait_search_done(sid, timeout=600)
            count = client.get_search_count(sid)
            return folder_path, count
        except AuthExpired:
            raise
        except ApiError as e:
            last_err = e
            if _is_cached_search_expired(e) and attempt < max_retries - 1:
                time.sleep(0.3 * (attempt + 1))
                continue
            break
        except Exception as e:
            last_err = e
            break
    logger.error(f'Analyze fallita per {api_folder!r}: {last_err}')
    return folder_path, -1


def analyze_archive(client: WebClient, archive: str, pool: ThreadPoolExecutor,
                    progress: Progress, stop_event: threading.Event,
                    logger: logging.Logger,
                    folder_include: list[re.Pattern],
                    folder_exclude: list[re.Pattern]) -> dict:
    """Analizza la struttura di un archivio in parallelo. Ritorna dict di stats."""
    logger.info(f'=== ANALYZE: {archive} ===')
    try:
        folders = client.list_all_folders(archive)
    except AuthExpired:
        raise
    except ApiError as e:
        logger.error(f'Folder list fallito per {archive!r}: {e}')
        return {'name': archive, 'error': str(e), 'total_folders': 0,
                'total_messages': 0, 'folders': []}

    if folder_include:
        folders = [f for f in folders if any(r.search(f) for r in folder_include)]
    if folder_exclude:
        folders = [f for f in folders if not any(r.search(f) for r in folder_exclude)]

    progress.inc(total_folders=len(folders))

    futures = {pool.submit(analyze_folder, client, archive, fp, logger): fp
               for fp in folders}
    folder_counts: list[dict] = []
    for fut in as_completed(futures):
        if stop_event.is_set():
            break
        try:
            fp, cnt = fut.result()
        except AuthExpired:
            raise
        except Exception as e:
            logger.error(f'Analyze future exception: {e}')
            cnt = -1
            fp = futures[fut]
        if cnt >= 0:
            folder_counts.append({'path': fp, 'count': cnt})
            progress.inc(done_msgs=cnt, total_msgs=cnt)
        progress.inc(done_folders=1)
        progress.update(current_folder=f'{archive}/{fp}')

    folder_counts.sort(key=lambda x: x['count'], reverse=True)
    return {
        'name': archive,
        'total_folders': len(folder_counts),
        'total_messages': sum(f['count'] for f in folder_counts),
        'folders': folder_counts,
    }


def run_analyze(client: WebClient, archives: list[str], workers: int,
                output_root: Path, stop_event: threading.Event,
                logger: logging.Logger, json_path: Path,
                folder_include: list[re.Pattern],
                folder_exclude: list[re.Pattern]) -> dict:
    """Esegue l'analisi su tutti gli archivi e salva il JSON."""
    progress = Progress()
    progress.start()
    t0 = time.time()

    result_archives: list[dict] = []
    aborted = False

    try:
        with ThreadPoolExecutor(max_workers=workers,
                                 thread_name_prefix='ana') as pool:
            for archive in archives:
                if stop_event.is_set():
                    break
                try:
                    info = analyze_archive(client, archive, pool, progress,
                                           stop_event, logger,
                                           folder_include, folder_exclude)
                    result_archives.append(info)
                except AuthExpired:
                    aborted = True
                    stop_event.set()
                    break
                except Exception as e:
                    logger.exception(f'Errore su archivio {archive!r}: {e}')
    finally:
        progress.stop()

    elapsed = time.time() - t0

    # Top folders globali
    all_folders: list[dict] = []
    for arc in result_archives:
        for f in arc.get('folders', []):
            all_folders.append({
                'archive': arc['name'],
                'folder': f['path'],
                'count': f['count'],
            })
    all_folders.sort(key=lambda x: x['count'], reverse=True)

    summary = {
        'scanned_at': datetime.now(timezone.utc).isoformat(),
        'duration_seconds': round(elapsed, 2),
        'host': getattr(client, 'base_url', ''),
        'workers': workers,
        'aborted': aborted or stop_event.is_set(),
        'archive_count': len(result_archives),
        'total_folders': sum(a.get('total_folders', 0) for a in result_archives),
        'total_messages': sum(a.get('total_messages', 0) for a in result_archives),
        'top_folders': all_folders[:50],
        'archives': result_archives,
    }

    json_path.parent.mkdir(parents=True, exist_ok=True)
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    # Report a video
    print()
    print('=' * 70)
    print('ANALISI COMPLETATA')
    print('=' * 70)
    print(f'Tempo:                 {elapsed/60:,.2f} minuti ({elapsed:,.1f}s)')
    print(f'Archivi analizzati:    {len(result_archives)}')
    print(f'Cartelle totali:       {summary["total_folders"]:,}')
    print(f'Messaggi totali:       {summary["total_messages"]:,}')
    avg_per_folder = (summary['total_messages'] / summary['total_folders']
                      if summary['total_folders'] else 0)
    print(f'Media per cartella:    {avg_per_folder:,.0f}')
    print()
    print('Stima tempo download a 50 msg/s: '
          f'{summary["total_messages"]/50/3600:,.1f} h')
    print('Stima tempo download a 200 msg/s: '
          f'{summary["total_messages"]/200/3600:,.1f} h')
    print()
    print('--- Top 20 cartelle per messaggi ---')
    for i, f in enumerate(all_folders[:20], 1):
        line = f'{i:>3}. {f["count"]:>8,}  {f["archive"]}/{f["folder"]}'
        print(line[:130])
    print()
    print('--- Top 20 archivi per messaggi ---')
    arc_sorted = sorted(result_archives, key=lambda a: a.get('total_messages', 0),
                        reverse=True)
    for i, arc in enumerate(arc_sorted[:20], 1):
        print(f'{i:>3}. {arc.get("total_messages", 0):>8,}  '
              f'{arc.get("total_folders", 0):>4} cartelle  {arc["name"]}')
    print()
    print(f'JSON salvato in: {json_path}')

    return summary


def export_archive(client: WebClient, archive: str, output_root: Path,
                   state: WebApiStateDB, progress: Progress, cfg: dict,
                   stop_event: threading.Event, logger: logging.Logger,
                   folder_include: list[re.Pattern],
                   folder_exclude: list[re.Pattern],
                   download_pool: ThreadPoolExecutor | None = None):
    """Enumera tutte le cartelle di un archivio e le esporta."""
    if stop_event.is_set():
        return

    logger.info(f'=== ARCHIVIO: {archive} ===')
    try:
        folders = client.list_all_folders(archive)
    except AuthExpired:
        raise
    except ApiError as e:
        logger.error(f'Enumerazione cartelle fallita per archivio {archive!r}: {e}')
        return

    if folder_include:
        folders = [f for f in folders if any(r.search(f) for r in folder_include)]
    if folder_exclude:
        folders = [f for f in folders if not any(r.search(f) for r in folder_exclude)]

    logger.info(f'{archive}: {len(folders)} cartelle dopo filtri')
    if not cfg.get('known_total'):
        progress.inc(total_folders=len(folders))

    for folder_path in folders:
        if stop_event.is_set():
            break
        export_folder(client, archive, folder_path, output_root, state,
                      progress, cfg, stop_event, logger,
                      download_pool=download_pool)


# ============================================================
# WIZARD
# ============================================================

def ask_bearer_token() -> str:
    """Prompt mascherato per il Bearer token."""
    print()
    print('Per ottenere il token:')
    print('  1. Logga in MailStore Web Access (https://HOST:8462/app/)')
    print('  2. DevTools → Network → seleziona una request /api/...')
    print('  3. Header "Authorization: Bearer XXXX" → copia XXXX')
    print()
    while True:
        try:
            t = getpass.getpass('Bearer token (input mascherato): ').strip()
        except (EOFError, KeyboardInterrupt):
            sys.exit(130)
        if t.lower().startswith('bearer '):
            t = t[7:].strip()
        if t:
            return t
        print('  Token vuoto, riprova.')


def run_wizard(defaults: dict) -> dict:
    banner('MailStore Export via Web API — Wizard interattivo')

    section('1/4 — Connessione Web API')
    host = ask('Host MailStore', default=defaults.get('host') or '127.0.0.1')
    port = ask_int('Porta Web Access', default=defaults.get('port') or 8462,
                   min_val=1, max_val=65535)
    base_url = f'https://{host}:{port}'

    username = defaults.get('username') or ask('Username MailStore',
                                               default='admin')
    password = defaults.get('password') or ask_password('Password')

    client = WebClient(base_url, username=username, password=password,
                       verify_tls=False)

    print()
    print(f'  Login e verifica API a {base_url}...')
    try:
        client.authenticate()
    except AuthExpired as e:
        print(f'  {sym("✗", "X")} Login fallito: {e.message}')
        sys.exit(2)
    except ApiError as e:
        print(f'  {sym("✗", "X")} Errore di rete: {e}')
        sys.exit(2)

    try:
        archives = client.get_archives()
    except AuthExpired:
        print(f'  {sym("✗", "X")} Token non valido (errore inatteso post-login).')
        sys.exit(2)
    except ApiError as e:
        print(f'  {sym("✗", "X")} API error: {e}')
        sys.exit(2)
    print(f'  {sym("✓", "OK")} Connesso come {username}. Trovati {len(archives)} archivi.')

    section('2/4 — Selezione archivi')
    chosen = select_archives_interactive(archives)
    if not chosen:
        print('Nessun archivio selezionato. Esco.')
        sys.exit(0)

    print()
    print('Filtri opzionali sulle cartelle (regex, vuoto per disattivare):')
    include_re_str = ask('Includi solo cartelle che matchano regex', default='',
                         allow_empty=True) if False else ''  # default off
    # Più semplice: chiediamo solo l'exclude (caso più comune: trash/spam)
    exclude_re_str = ask('Pattern regex per ESCLUDERE cartelle (vuoto = nessuna esclusione)',
                         default='', allow_empty=True)

    section('3/4 — Cartella di output')
    default_out = defaults.get('output') or str(Path.cwd() / 'mailstore_webapi_export')
    output = ask_path('Path cartella output', default=default_out)

    section('4/4 — Opzioni')
    workers = ask_int('Worker paralleli (download, consigliato 16-64 su LAN; '
                      'oltre 200 il server tende a saturare)',
                      default=defaults.get('workers') or 32,
                      min_val=1, max_val=None)
    dedup = ask_yes_no('Deduplicare via Message-ID '
                       '(salta duplicati cross-archive/folder)?',
                       default=bool(defaults.get('dedup_message_id')))
    split_by_year = ask_yes_no('Suddividere in sottocartelle per anno dentro '
                               'ogni archivio (es. "archivio/2023/")?',
                               default=bool(defaults.get('split_by_year')))

    section('Riepilogo')
    print(f'  URL         : {base_url}')
    print(f'  Output      : {output}')
    print(f'  Archivi     : {len(chosen)} selezionati')
    if exclude_re_str:
        print(f'  Exclude     : {exclude_re_str}')
    print(f'  Workers     : {workers}')
    print(f'  Dedup Msg-ID: {"sì" if dedup else "no"}')
    print(f'  Split anno  : {"sì" if split_by_year else "no"}')
    print()
    if not ask_yes_no('Avviare l\'export?', default=True):
        print('Annullato.')
        sys.exit(0)

    return {
        'host': host, 'port': port,
        'username': username, 'password': password,
        'output': output, 'workers': workers,
        'archives': chosen,
        'folder_exclude': [exclude_re_str] if exclude_re_str else [],
        'folder_include': [include_re_str] if include_re_str else [],
        'dedup_message_id': dedup,
        'split_by_year': split_by_year,
    }


# ============================================================
# DIAGNOSTICA: DOCTOR / RECONCILE / RETRY
# ============================================================

def _diagnose_archive(client: WebClient, archive: str,
                      logger: logging.Logger) -> tuple[list[str], list[dict], bool]:
    """Cammina l'albero cartelle di un archivio segnalando OGNI errore.

    A differenza di list_all_folders() — che scarta in silenzio le sottocartelle
    in errore (continue) — qui raccogliamo path, status HTTP e messaggio di ogni
    fallimento. Ritorna (folders, errors, root_empty).
    """
    folders: list[str] = []
    errors: list[dict] = []
    seen: set[str] = set()
    queue: list[str | None] = [None]  # None = root
    root_empty = False
    while queue:
        parent = queue.pop(0)
        try:
            children = client.get_folders(archive, parent)
        except AuthExpired:
            raise
        except ApiError as e:
            if parent is None and e.status == 404:
                root_empty = True
                continue
            errors.append({
                'parent': parent or '(root)',
                'status': getattr(e, 'status', 0) or 0,
                'message': (getattr(e, 'message', None) or str(e))[:160],
            })
            logger.warning('doctor: %s @ %r -> HTTP %s: %s', archive,
                           parent, getattr(e, 'status', 0), e)
            continue
        for f in children:
            fp = f.get('fullPath')
            if not fp or fp in seen:
                continue
            seen.add(fp)
            folders.append(fp)
            if f.get('hasChildren'):
                queue.append(fp)
    return folders, errors, root_empty


def run_doctor(client: WebClient, archives: list[str], logger: logging.Logger,
               json_out: Path | None = None,
               stop_event: threading.Event | None = None) -> int:
    """Health-check struttura: enumera archivi/cartelle e rende VISIBILE ogni
    errore di accesso che l'export normalmente ignora. Ritorna il numero totale
    di errori di accesso (0 = tutto raggiungibile)."""
    print('=' * 70)
    print('DOCTOR — diagnostica struttura archivi')
    print('=' * 70)
    try:
        all_arc = client.get_archives()
    except AuthExpired:
        print(f'{sym("✗", "X")} Autenticazione fallita.', file=sys.stderr)
        return 1
    except ApiError as e:
        print(f'{sym("✗", "X")} get_archives fallito: {e}', file=sys.stderr)
        return 1

    arc_meta = {a.get('name'): a for a in all_arc}
    targets = archives if archives else [a.get('name') for a in all_arc]
    print(f'Archivi da controllare: {len(targets)} '
          f'(su {len(all_arc)} totali sul server)')
    print()

    report_archives: list[dict] = []
    total_folders = 0
    total_errors = 0
    empty_count = 0
    for name in targets:
        if stop_event is not None and stop_event.is_set():
            break
        meta = arc_meta.get(name, {})
        # Archivio dichiarato vuoto dal server: niente cartelle, è normale.
        if name in arc_meta and not meta.get('containsFolders', True):
            empty_count += 1
            print(f'  {sym("◦", "o")} {name}: archivio vuoto (containsFolders=false)')
            report_archives.append({'archive': name, 'empty': True,
                                    'folders': 0, 'errors': []})
            continue
        try:
            folders, errors, root_empty = _diagnose_archive(client, name, logger)
        except AuthExpired:
            print(f'{sym("✗", "X")} Autenticazione scaduta durante doctor.',
                  file=sys.stderr)
            break
        total_folders += len(folders)
        total_errors += len(errors)
        if root_empty:
            empty_count += 1
        mark = sym('✓', 'OK') if not errors else sym('✗', 'X')
        extra = f', {len(errors)} ERRORI di accesso' if errors else ''
        print(f'  {mark} {name}: {len(folders):,} cartelle{extra}')
        for er in errors:
            print(f'        {sym("↳", "->")} HTTP {er["status"]} su '
                  f'«{er["parent"]}»: {er["message"]}')
        report_archives.append({'archive': name, 'empty': root_empty,
                                'folders': len(folders), 'errors': errors})

    print()
    print('-' * 70)
    print(f'Archivi controllati:    {len(report_archives)}')
    print(f'Cartelle raggiungibili: {total_folders:,}')
    print(f'Archivi vuoti:          {empty_count}')
    print(f'Errori di accesso:      {total_errors}')
    if total_errors:
        print()
        print(f'{sym("⚠", "!")}  Alcune cartelle NON sono raggiungibili: quella '
              f'parte di archivio')
        print('   NON verrebbe esportata. Cause tipiche: HTTP 500 transitorio '
              '(riprova')
        print('   il doctor) o permessi/corruzione lato MailStore su quel ramo.')
    else:
        print()
        print(f'{sym("✓", "OK")}  Tutte le cartelle sono raggiungibili.')

    if json_out is not None:
        report = {
            'generated_at': datetime.now().isoformat(timespec='seconds'),
            'host': getattr(client, 'base_url', ''),
            'archives_checked': len(report_archives),
            'total_folders': total_folders,
            'empty_archives': empty_count,
            'total_access_errors': total_errors,
            'archives': report_archives,
        }
        json_out = json_out.expanduser().resolve()
        json_out.parent.mkdir(parents=True, exist_ok=True)
        with open(json_out, 'w', encoding='utf-8') as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
        print(f'\nReport salvato: {json_out}')
    return total_errors


def run_reconcile(state: WebApiStateDB, json_out: Path | None = None) -> dict:
    """Riconciliazione SOLO da state.db (nessun carico sul server): per ogni
    cartella confronta atteso (folder_counts) vs esportato vs fallito e calcola
    il gap. Utile per scoprire dove l'export non ha coperto l'archivio."""
    folder_counts = state.all_folder_counts()
    exported = state.exported_counts_by_folder()
    failed = state.failed_counts_by_folder()

    per_archive: dict[str, dict] = {}
    folder_gaps: list[dict] = []
    for fc in folder_counts:
        a = fc['archive']
        fpath = fc['folder']
        exp = fc['found']
        got = exported.get((a, fpath), 0)
        fail = failed.get((a, fpath), 0)
        gap = exp - got - fail
        d = per_archive.setdefault(
            a, {'archive': a, 'expected': 0, 'exported': 0,
                'failed': 0, 'gap': 0, 'folders': 0})
        d['expected'] += exp
        d['exported'] += got
        d['failed'] += fail
        d['gap'] += gap
        d['folders'] += 1
        if gap > 0:
            folder_gaps.append({'archive': a, 'folder': fpath,
                                'expected': exp, 'exported': got,
                                'failed': fail, 'gap': gap})

    archives_sorted = sorted(per_archive.values(),
                             key=lambda x: x['gap'], reverse=True)
    folder_gaps.sort(key=lambda x: x['gap'], reverse=True)

    tot_exp = sum(a['expected'] for a in archives_sorted)
    tot_got = sum(a['exported'] for a in archives_sorted)
    tot_fail = sum(a['failed'] for a in archives_sorted)
    tot_gap = sum(a['gap'] for a in archives_sorted)

    print('=' * 70)
    print('RECONCILE — riconciliazione da state.db')
    print('=' * 70)
    print(f'Cartelle tracciate:  {len(folder_counts):,}')
    print(f'Attesi (search):     {tot_exp:,}')
    print(f'Esportati (.eml):    {tot_got:,}')
    print(f'Falliti (DB):        {tot_fail:,}')
    print(f'GAP non coperti:     {tot_gap:,}')
    print()
    print('NB: dai run con questa versione "atteso" è già RIFERITO al filtro')
    print('    anno/mese usato, quindi il GAP è un vero "mancante". Se invece il')
    print('    folder_counts proviene da run PRECEDENTI (conteggio non filtrato),')
    print('    parte del GAP può essere "escluso dal filtro". Il dato sempre')
    print('    inequivocabile resta "falliti".')
    print()
    print('--- Per archivio (ordinati per GAP) ---')
    print(f'{"GAP":>10} {"falliti":>9} {"esport.":>9} {"atteso":>9}  archivio')
    for a in archives_sorted:
        if a['gap'] == 0 and a['failed'] == 0:
            continue
        print(f'{a["gap"]:>10,} {a["failed"]:>9,} {a["exported"]:>9,} '
              f'{a["expected"]:>9,}  {a["archive"]}')
    if folder_gaps:
        print()
        print('--- Top 20 cartelle per GAP ---')
        for g in folder_gaps[:20]:
            line = (f'{g["gap"]:>8,}  (fail:{g["failed"]}, '
                    f'got:{g["exported"]}/{g["expected"]})  '
                    f'{g["folder"]}')
            print(line[:130])

    report = {
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'total_expected': tot_exp,
        'total_exported': tot_got,
        'total_failed': tot_fail,
        'total_gap': tot_gap,
        'by_archive': archives_sorted,
        'folder_gaps': folder_gaps,
    }
    if json_out is not None:
        json_out = json_out.expanduser().resolve()
        json_out.parent.mkdir(parents=True, exist_ok=True)
        with open(json_out, 'w', encoding='utf-8') as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
        print(f'\nReport salvato: {json_out}')
    return report


def run_retry_failed(client: WebClient, state: WebApiStateDB,
                     output_root: Path, cfg: dict, logger: logging.Logger,
                     stop_event: threading.Event,
                     archive_filter: set[str] | None = None,
                     skip_permanent: bool = False,
                     workers: int = 8) -> int:
    """Ri-scarica SOLO i messaggi presenti in failed_messages. Su successo li
    rimuove dalla tabella; su fallimento aggiorna attempts/status. Ritorna il
    numero di messaggi recuperati."""
    items = state.failed_for_retry(skip_permanent=skip_permanent)
    if archive_filter:
        items = [it for it in items if it['archive'] in archive_filter]

    if not items:
        print('Nessun messaggio da ritentare '
              '(failed_messages vuota o tutti esclusi dai filtri).')
        return 0

    note = []
    if archive_filter:
        note.append(f'archivi: {", ".join(sorted(archive_filter))}')
    if skip_permanent:
        note.append('saltati i permanenti')
    suffix = f' ({"; ".join(note)})' if note else ''
    print(f'Ri-tento {len(items):,} messaggi falliti{suffix}…')

    try:
        client._ensure_token()
    except AuthExpired as e:
        print(f'{sym("✗", "X")} Login fallito: {e.message}', file=sys.stderr)
        return 0

    progress = Progress()
    progress.update(total_msgs=len(items), current_folder='retry-failed')
    progress.start()

    recovered = 0
    still = 0
    counter_lock = threading.Lock()

    def _retry_one(item: dict) -> bool:
        nonlocal recovered, still
        if stop_event.is_set():
            return False
        try:
            download_and_save(client, item, item['archive'], output_root,
                              state, progress, cfg, logger)
            state.clear_failed(item['gid'], item['mid'])
            with counter_lock:
                recovered += 1
            return True
        except AuthExpired:
            stop_event.set()
            raise
        except Exception:
            # download_and_save ha già aggiornato attempts/status nel DB.
            with counter_lock:
                still += 1
            return False

    try:
        with ThreadPoolExecutor(max_workers=max(1, workers),
                                thread_name_prefix='retry') as pool:
            futs = [pool.submit(_retry_one, it) for it in items]
            for fut in as_completed(futs):
                if stop_event.is_set():
                    break
                try:
                    fut.result()
                except AuthExpired:
                    stop_event.set()
                    break
                except Exception:
                    pass
    finally:
        progress.stop()

    remaining = state.failed_stats()
    print()
    print('=' * 60)
    print('RETRY-FAILED COMPLETATO')
    print('=' * 60)
    print(f'Ritentati:             {len(items):,}')
    print(f'{sym("✓", "OK")} Recuperati:          {recovered:,}')
    print(f'{sym("✗", "X")} Ancora falliti:      {still:,}')
    print(f'Falliti residui in DB: {remaining["count"]:,} '
          f'({remaining["permanent"]:,} permanenti, '
          f'{remaining["transient"]:,} transitori)')
    if remaining['permanent']:
        print()
        print(f'{sym("⚠", "!")}  I {remaining["permanent"]:,} permanenti sono '
              f'messaggi corrotti lato MailStore:')
        print('   ritentarli non aiuta. Vanno recuperati/riparati sul server.')
    logger.info('retry-failed: ritentati=%d recuperati=%d ancora_ko=%d',
                len(items), recovered, still)
    return recovered


# ============================================================
# SEARCH MODE (cerca una parola ed esporta solo i match)
# ============================================================

# La search-cache di MailStore satura facilmente: >8 search concorrenti
# iniziano a restituire 500 "cached search expired". Cap come per --analyze.
MAX_PARALLEL_SEARCHES = 8

# Page size per /api/searches/{id}/results.
SEARCH_RESULTS_PAGE_SIZE = 500


def _item_matches_date_filter(item: dict, date_intervals, months) -> bool:
    """Stesso filtro periodo dell'export, applicato al singolo risultato.

    - `date_intervals` (da _build_date_intervals): la data dell'item deve
      cadere in almeno un intervallo (estremi inclusi);
    - altrimenti, soli `months` (senza anno): il mese deve essere tra quelli;
    - nessun filtro: True.
    Item senza data (o non parsabile) NON passano un filtro attivo, come
    nell'export.
    """
    if date_intervals:
        dt = _item_dt(item)
        if dt is None:
            return False
        return any(lo <= dt <= hi for lo, hi in date_intervals)
    if months:
        _yr, mo = _item_year_month(item)
        return mo in months
    return True


def _collect_search_items(client, sid: str, total: int, archive: str,
                          stop_event: threading.Event,
                          logger: logging.Logger,
                          include_re: list, exclude_re: list,
                          cfg: dict | None = None,
                          page_size: int = SEARCH_RESULTS_PAGE_SIZE) -> dict:
    """Pagina su /results e raccoglie i match come item pronti per il download.

    Filtri (nell'ordine): include/exclude sul path della cartella SENZA
    prefisso archivio (es. "Posta in arrivo/2024", come l'export), periodo (anni/mesi/range come
    l'export), skip-list `excluded_keys` (--exclude-failed / --exclude-from).

    Ritorna {'items', 'seen', 'filtered', 'error'}:
      seen     = item letti dal server (prima dei filtri);
      filtered = item scartati dai filtri;
      error    = messaggio se la paginazione si è interrotta, altrimenti None.
    La raccolta è PARZIALE se error è valorizzato o seen < total: il chiamante
    deve segnalarlo, non spacciare il conteggio per completo.
    """
    cfg = cfg or {}
    date_intervals = cfg.get('date_intervals')
    months = cfg.get('months') or set()
    excluded = cfg.get('excluded_keys') or set()

    items: list = []
    seen = filtered = 0
    error = None
    start = 0
    prefix = archive + '/'
    while start < total and not stop_event.is_set():
        try:
            res = client.get_search_results(sid, start, page_size)
        except AuthExpired:
            raise
        except Exception as e:
            error = (f'paginazione interrotta a offset {start:,}/{total:,}: '
                     f'{e}')
            logger.warning('Search results %r: %s', archive, error)
            break
        batch = res.get('searchResultItems') or []
        if not batch:
            break
        for it in batch:
            seen += 1
            gid, mid = it.get('gid'), it.get('mid')
            if gid is None or mid is None:
                filtered += 1
                continue
            folder = it.get('folder') or ''
            # L'export filtra i path SENZA prefisso archivio (vedi
            # list_all_folders): stessa regex -> stesso risultato.
            rel = (folder[len(prefix):] if folder.startswith(prefix)
                   else folder)
            if include_re and not any(p.search(rel) for p in include_re):
                filtered += 1
                continue
            if exclude_re and any(p.search(rel) for p in exclude_re):
                filtered += 1
                continue
            if not _item_matches_date_filter(it, date_intervals, months):
                filtered += 1
                continue
            if f'{gid}/{mid}' in excluded:
                filtered += 1
                continue
            items.append({
                'gid': gid,
                'mid': mid,
                'folder': folder or f'{archive}/_unknown',
                'subject': it.get('subject') or '',
                'date': it.get('date') or it.get('messageDate') or '',
            })
        start += page_size
    if error is None and seen < total:
        if stop_event.is_set():
            error = f'interrotta: letti {seen:,} risultati su {total:,}'
        else:
            error = (f'il server ha restituito {seen:,} risultati su '
                     f'{total:,} attesi')
        logger.warning('Search results %r: %s', archive, error)
    return {'items': items, 'seen': seen, 'filtered': filtered, 'error': error}


def _search_archive(client, archive: str, query: str, scope: dict,
                    stop_event: threading.Event, logger: logging.Logger,
                    include_re: list, exclude_re: list,
                    cfg: dict | None = None) -> dict:
    """Ricerca ricorsiva su un archivio. Non solleva (tranne AuthExpired):
    gli errori finiscono in result['error'] così l'archivio NON appare come
    "0 match" quando in realtà la ricerca è fallita."""
    result = {'archive': archive, 'server_total': 0, 'items': [],
              'seen': 0, 'filtered': 0, 'error': None, 'partial': False}
    if stop_event.is_set():
        result['error'] = 'interrotta'
        return result
    try:
        sid = client.create_text_search(query, scope, folder=archive,
                                        recursive=True)
        client.wait_search_done(sid, timeout=600)
        total = client.get_search_count(sid)
    except AuthExpired:
        raise
    except Exception as e:
        logger.error('Search fallita su archivio %r: %s', archive, e)
        result['error'] = f'ricerca fallita: {e}'
        return result
    result['server_total'] = total
    if total:
        col = _collect_search_items(client, sid, total, archive, stop_event,
                                    logger, include_re, exclude_re, cfg)
        result.update(items=col['items'], seen=col['seen'],
                      filtered=col['filtered'])
        if col['error']:
            result['error'] = col['error']
            result['partial'] = True
    return result


def _format_search_row(i: int, n: int, r: dict) -> str:
    """Riga di avanzamento per archivio (anteprima ed export)."""
    head = f'  [{i}/{n}] {r["archive"][:34]:<34} '
    if r['error'] and not r['partial']:
        return head + f'{"ERRORE":>9}  {r["error"][:70]}'
    line = head + f'{len(r["items"]):>9,} match'
    if r['filtered']:
        line += f'  (server {r["server_total"]:,}, {r["filtered"]:,} esclusi dai filtri)'
    if r['partial']:
        line += f'  PARZIALE: letti {r["seen"]:,}/{r["server_total"]:,}'
    return line


def run_search(client, archives: list, query: str, scope: dict,
               output_root: Path, state: WebApiStateDB, cfg: dict,
               stop_event: threading.Event, logger: logging.Logger,
               include_re: list, exclude_re: list,
               workers: int = 8, preview_only: bool = False,
               json_out: Path | None = None) -> dict:
    """Cerca `query` negli archivi selezionati e, se non preview, esporta in
    .eml SOLO le email che corrispondono.

    Due fasi:
      1. ricerca (parallelismo limitato: la search-cache di MailStore satura);
      2. download dei match (resume-aware via state.db, atomic write, dedup).

    Applica gli stessi filtri dell'export (cartelle, periodo, skip-list).
    In preview stampa conteggi per archivio + un campione e non scarica nulla.

    Ritorna un riepilogo: {'matches', 'exported', 'skipped', 'failed',
    'incomplete': [archivi con errore/parziali], 'auth_failed'}.
    """
    search_workers = min(max(1, workers), MAX_PARALLEL_SEARCHES)
    fields = ', '.join(k for k, v in scope.items() if v) or '(nessuno)'
    mode = 'ANTEPRIMA' if preview_only else 'RICERCA + EXPORT'
    summary = {'matches': 0, 'exported': 0, 'skipped': 0, 'failed': 0,
               'incomplete': [], 'auth_failed': False, 'interrupted': False}
    print()
    print(f'{mode}: "{query}" su {len(archives)} archivio/i  (campi: {fields})')
    if cfg.get('date_intervals'):
        spans = ', '.join(f'{lo:%Y-%m-%d}→{hi:%Y-%m-%d}'
                          for lo, hi in sorted(cfg['date_intervals']))
        print(f'Periodo: {spans}')
    elif cfg.get('months'):
        print(f'Periodo: mesi {sorted(cfg["months"])} (ogni anno)')
    print()

    # ---- Fase 1: ricerca ----
    results: list = []
    done = 0
    try:
        with ThreadPoolExecutor(max_workers=search_workers,
                                thread_name_prefix='search') as pool:
            futs = {pool.submit(_search_archive, client, a, query, scope,
                                stop_event, logger, include_re, exclude_re,
                                cfg): a
                    for a in archives}
            for fut in as_completed(futs):
                arc = futs[fut]
                try:
                    r = fut.result()
                except AuthExpired:
                    summary['auth_failed'] = True
                    stop_event.set()
                    continue
                except Exception as e:  # difensivo: _search_archive non solleva
                    logger.exception('Search worker exception su %r: %s', arc, e)
                    r = {'archive': arc, 'server_total': 0, 'items': [],
                         'seen': 0, 'filtered': 0, 'error': str(e),
                         'partial': False}
                done += 1
                results.append(r)
                print(_format_search_row(done, len(archives), r))
    except AuthExpired:
        summary['auth_failed'] = True
        stop_event.set()

    all_items = [(r['archive'], it) for r in results for it in r['items']]
    total_matches = len(all_items)
    incomplete = [r for r in results if r['error']]
    # Archivi mai cercati (interruzione/auth) contano come incompleti.
    searched = {r['archive'] for r in results}
    never = [a for a in archives if a not in searched]
    summary['matches'] = total_matches
    summary['incomplete'] = [r['archive'] for r in incomplete] + never

    print()
    print('=' * 60)
    print(f'TOTALE: {total_matches:,} email corrispondono a "{query}"')
    if summary['incomplete']:
        warn = sym('⚠', '!')
        print(f'{warn}  RISULTATO INCOMPLETO: {len(summary["incomplete"])} '
              f'archivio/i con errori o risultati parziali:')
        for r in incomplete:
            print(f'     - {r["archive"]}: {r["error"][:90]}')
        for a in never:
            print(f'     - {a}: non cercato (interruzione)')
        print('   Rilancia la stessa ricerca più tardi: le email già esportate '
              'vengono saltate.')
    print('=' * 60)
    logger.info('search: query=%r preview=%s match=%d archivi=%d incompleti=%s',
                query, preview_only, total_matches, len(archives),
                summary['incomplete'])

    # ---- Dump JSON opzionale (utile per script/cron) ----
    if json_out:
        try:
            payload = {
                'query': query,
                'scope': scope,
                'total_matches': total_matches,
                'complete': not summary['incomplete'],
                'archives': [{'archive': r['archive'],
                              'matches': len(r['items']),
                              'server_total': r['server_total'],
                              'filtered': r['filtered'],
                              'partial': r['partial'],
                              'error': r['error']}
                             for r in results],
                'not_searched': never,
                'items': [{**it, 'archive': a} for a, it in all_items],
            }
            json_out.parent.mkdir(parents=True, exist_ok=True)
            with open(json_out, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            print(f'JSON:   {json_out}')
        except Exception as e:
            logger.error('Scrittura JSON match fallita: %s', e)

    if preview_only:
        sample = all_items[:20]
        if sample:
            print()
            print(f'Anteprima (prime {len(sample)} di {total_matches:,}):')
            for a, it in sample:
                subj = (decode_subject(it['subject']) or '(senza oggetto)')[:58]
                d = (it.get('date') or '')[:19].replace('T', ' ')
                print(f'  {d:<19}  {it["folder"][:36]:<36}  {subj}')
        print()
        if summary['auth_failed']:
            print(f'{sym("✗", "X")} Autenticazione fallita durante la ricerca.')
        else:
            print('Anteprima completata. Premi "Esporta risultati" per '
                  'scaricare gli .eml corrispondenti.')
        return summary

    if summary['auth_failed']:
        print(f'{sym("✗", "X")} Autenticazione fallita: rilancia la ricerca.')
        return summary
    if total_matches == 0 or stop_event.is_set():
        summary['interrupted'] = stop_event.is_set()
        return summary

    # ---- Fase 2: download dei match (resume-aware) ----
    print()
    print(f'Scarico {total_matches:,} email…')
    progress = Progress()
    progress.update(total_msgs=total_matches,
                    current_folder=f'search:{query[:30]}')
    progress.start()

    counter_lock = threading.Lock()
    counts = {'exported': 0, 'skipped': 0, 'failed': 0}

    def _dl_one(archive: str, item: dict):
        if stop_event.is_set():
            return
        # Resume: salta i (gid, mid) già esportati in un run precedente
        # (anche dall'export completo, se l'output è lo stesso).
        if state.is_api_exported(item['gid'], item['mid']):
            progress.inc(done_msgs=1, skipped_msgs=1, skip_resume=1)
            with counter_lock:
                counts['skipped'] += 1
            return
        try:
            download_and_save(client, item, archive, output_root, state,
                              progress, cfg, logger)
            with counter_lock:
                counts['exported'] += 1
        except AuthExpired:
            stop_event.set()
            raise
        except Exception:
            # download_and_save ha già registrato il fallimento nel DB.
            progress.inc(failed_msgs=1)
            with counter_lock:
                counts['failed'] += 1

    try:
        with ThreadPoolExecutor(max_workers=max(1, workers),
                                thread_name_prefix='dl') as pool:
            futs = [pool.submit(_dl_one, a, it) for a, it in all_items]
            for fut in as_completed(futs):
                try:
                    fut.result()
                except AuthExpired:
                    summary['auth_failed'] = True
                    stop_event.set()
                except Exception:
                    pass
    finally:
        progress.stop()

    summary.update(counts)
    summary['interrupted'] = stop_event.is_set()
    stats = state.api_stats()
    print()
    print('=' * 60)
    print('RICERCA + EXPORT COMPLETATA')
    print('=' * 60)
    print(f'Email trovate:         {total_matches:,}')
    print(f'{sym("✓", "OK")} Esportate:           {counts["exported"]:,}')
    print(f'Saltate (resume):      {counts["skipped"]:,} '
          f'(già presenti in questa cartella di output)')
    print(f'{sym("✗", "X")} Fallite:             {counts["failed"]:,}'
          + ('  -> recuperabili con --retry-failed' if counts['failed'] else ''))
    print(f'Volume totale in DB:   {stats["total_size"] / (1024**3):,.2f} GB '
          f'({stats["count"]:,} email)')
    if summary['auth_failed']:
        print(f'{sym("✗", "X")} Autenticazione scaduta durante il download: '
              f'rilancia per completare (resume via state.db).')
    elif stop_event.is_set():
        print(f'{sym("⚠", "!")}  Interrotta: rilancia con la stessa parola per '
              f'riprendere (resume via state.db).')
    if summary['incomplete']:
        print(f'{sym("⚠", "!")}  Ricerca incompleta su '
              f'{len(summary["incomplete"])} archivio/i (vedi sopra).')
    logger.info('search-export: query=%r match=%d esportate=%d skip=%d fail=%d',
                query, total_matches, counts['exported'], counts['skipped'],
                counts['failed'])
    return summary


_SEARCH_ONLY_FLAGS = ('search_preview', 'search_no_subject', 'search_no_body',
                      'search_addresses', 'search_attachments',
                      'search_attachment_contents', 'search_output')
_OTHER_MODE_FLAGS = ('analyze', 'benchmark', 'scan_tmp', 'list_failed',
                     'doctor', 'reconcile', 'retry_failed', 'reset_state')


def validate_search_args(args) -> str | None:
    """Messaggio d'errore se la riga di comando di --search è malformata,
    altrimenti None. Una --search vuota o un --search-* senza --search NON
    devono mai ricadere nell'export completo di tutte le email."""
    q = getattr(args, 'search', None)
    if q is None:
        used = [f for f in _SEARCH_ONLY_FLAGS if getattr(args, f, None)]
        if used:
            flags = ', '.join('--' + f.replace('_', '-') for f in used)
            return f'{flags} richiede --search TESTO.'
        return None
    if not q.strip():
        return '--search vuoto: specifica la parola o frase da cercare.'
    other = [f for f in _OTHER_MODE_FLAGS if getattr(args, f, None)]
    if other:
        flags = ', '.join('--' + f.replace('_', '-') for f in other)
        return f'--search non si combina con {flags}.'
    return None


def _search_exit_code(summary: dict) -> int:
    """0 = tutto ok; 2 = auth fallita; 1 = ricerca incompleta, interrotta o
    download falliti (utile per script/cron e per la GUI)."""
    if summary.get('auth_failed'):
        return 2
    if (summary.get('incomplete') or summary.get('failed')
            or summary.get('interrupted')):
        return 1
    return 0


# ============================================================
# LOGGING
# ============================================================

def setup_logging(log_path: Path) -> logging.Logger:
    logger = logging.getLogger('mailstore_webapi_export')
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fh = logging.FileHandler(log_path, encoding='utf-8')
    fh.setFormatter(logging.Formatter(
        '%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s'))
    logger.addHandler(fh)
    return logger


# ============================================================
# MAIN
# ============================================================

def main():
    # Windows console/pipe defaults to cp1252: printing ✓ ⚠ ═ would raise
    # UnicodeEncodeError and silently kill the FINAL REPORT mid-print. Force
    # UTF-8 with errors='replace' so output never crashes on any code page.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        description='Export MailStore via Web Access REST API -> .eml locali',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument('--host', default=None, help='Host MailStore')
    parser.add_argument('--port', type=int, default=None,
                        help='Porta Web Access (default 8462)')
    parser.add_argument('--user', '--username', dest='username', default=None,
                        help='Username MailStore')
    parser.add_argument('--password', default=None,
                        help='Password (se omessa viene chiesta a runtime)')
    parser.add_argument('--token', default=None,
                        help='Bearer token statico (alternativa a user/password '
                             'ma scade in 5 min)')
    parser.add_argument('--output', type=Path, default=None,
                        help='Cartella output')
    parser.add_argument('--archive', action='append', default=[],
                        help='Nome archivio da esportare (ripetibile)')
    parser.add_argument('--exclude-folder', action='append', default=[],
                        help='Regex per escludere cartelle')
    parser.add_argument('--include-folder', action='append', default=[],
                        help='Regex per includere solo certe cartelle')
    parser.add_argument('--workers', type=int, default=32,
                        help='Worker paralleli per download (default 32, '
                             'consigliato 16-64 su LAN gigabit)')
    parser.add_argument('--max-write-failures', type=int, default=50,
                        help='Circuit breaker: ferma l\'export dopo N scritture '
                             'fallite CONSECUTIVE (default 50; 0 = disattivato). '
                             'Evita di macinare migliaia di errori quando la '
                             'cartella di output è bloccata (antivirus, disco '
                             'esterno in sola-lettura/disconnesso, share di rete).')
    parser.add_argument('--dedup-message-id', action='store_true',
                        help='Salta email con Message-ID già visto '
                             '(deduplica cross-archive/folder)')
    parser.add_argument('--split-by-year', action='store_true',
                        help='Suddividi in sottocartelle per anno dentro ogni '
                             'archivio (es. "li - liquidatori/2023/"). L\'anno '
                             'viene dall\'header Date; mail senza data -> "0000".')
    parser.add_argument('--count-first', action='store_true',
                        help='Conta TUTTI i messaggi prima di scaricare, così la '
                             'progress bar ha un totale fisso (no aggiornamenti '
                             'continui). Aggiunge una pre-passata di conteggio.')
    parser.add_argument('--year', type=int, action='append', default=[],
                        help='Esporta solo le email di questo anno (ripetibile, '
                             'es. --year 2023 --year 2024). Filtro applicato '
                             'PRIMA del download. Mail senza data vengono escluse.')
    parser.add_argument('--month', type=int, action='append', default=[],
                        help='Esporta solo le email di questo mese 1-12 '
                             '(ripetibile). Ha senso con un solo --year.')
    parser.add_argument('--date-from', default=None,
                        help='Esporta solo email dal giorno indicato (incluso), '
                             'formato YYYY-MM-DD. Filtro per RANGE di data, più '
                             'stringente di --year/--month: salta DIRETTAMENTE '
                             'alla finestra (niente scansione del resto).')
    parser.add_argument('--date-to', default=None,
                        help='Esporta solo email fino al giorno indicato '
                             '(incluso), formato YYYY-MM-DD. Combinabile con '
                             '--date-from per un intervallo esatto (anche un '
                             'singolo giorno: --date-from = --date-to).')
    parser.add_argument('--env-file', type=Path, default=None,
                        help='File .env da caricare (default: ./.env)')
    parser.add_argument('-i', '--interactive', action='store_true',
                        help='Forza il wizard')
    parser.add_argument('--no-interactive', action='store_true',
                        help='Disabilita il wizard')
    parser.add_argument('--analyze', action='store_true',
                        help='Modalità analisi: enumera cartelle e conta '
                             'messaggi SENZA scaricare. Salva un JSON di stats.')
    parser.add_argument('--analyze-output', type=Path, default=None,
                        help='Path del JSON di output per --analyze '
                             '(default: ./mailstore_analysis_YYYYMMDD_HHMMSS.json)')
    parser.add_argument('--analyze-all', action='store_true',
                        help='Con --analyze, scansiona TUTTI gli archivi '
                             '(salta la selezione interattiva)')
    parser.add_argument('--benchmark', action='store_true',
                        help='Modalità benchmark: misura msg/s a vari worker '
                             'count e suggerisce l\'ottimo. NON salva i .eml.')
    parser.add_argument('--benchmark-folder', default=None,
                        help='Cartella di test (formato "archive/path/sub"). '
                             'Se omessa, auto-detect.')
    parser.add_argument('--benchmark-samples', type=int, default=200,
                        help='Numero di messaggi da scaricare per ogni step '
                             '(default 200)')
    parser.add_argument('--benchmark-workers', default='4,8,16,32,48,64,96,128',
                        help='Lista CSV di worker count da provare '
                             '(default: 4,8,16,32,48,64,96,128)')
    parser.add_argument('--benchmark-output', type=Path, default=None,
                        help='Path JSON di output per --benchmark '
                             '(default: ./mailstore_benchmark_YYYYMMDD_HHMMSS.json)')
    parser.add_argument('--search', default=None, metavar='TESTO',
                        help='Modalità ricerca: cerca questa parola/frase negli '
                             'archivi selezionati ed esporta SOLO le email che '
                             'corrispondono. Combinabile con --search-preview.')
    parser.add_argument('--search-preview', action='store_true',
                        help='Con --search: mostra solo quante email '
                             'corrispondono (per archivio) + un campione, senza '
                             'scaricare nulla.')
    parser.add_argument('--search-no-subject', action='store_true',
                        help='Con --search: NON cercare nel campo Oggetto.')
    parser.add_argument('--search-no-body', action='store_true',
                        help='Con --search: NON cercare nel corpo del messaggio.')
    parser.add_argument('--search-addresses', action='store_true',
                        help='Con --search: cerca ANCHE in From/To/Cc/Bcc '
                             '(default: solo oggetto e corpo).')
    parser.add_argument('--search-attachments', action='store_true',
                        help='Con --search: cerca ANCHE nei nomi degli allegati.')
    parser.add_argument('--search-attachment-contents', action='store_true',
                        help='Con --search: cerca anche DENTRO il testo degli '
                             'allegati (più lento).')
    parser.add_argument('--search-output', type=Path, default=None,
                        help='Con --search: salva i match come JSON nel path '
                             'indicato (oltre/invece dell\'export).')
    parser.add_argument('--scan-tmp', action='store_true',
                        help='Dry-run: scansiona --output e lista i .eml.tmp '
                             'orfani senza cancellare nulla. Non richiede '
                             'credenziali MailStore.')
    parser.add_argument('--scan-tmp-output', type=Path, default=None,
                        help='Con --scan-tmp, salva il report come JSON nel '
                             'path indicato.')
    parser.add_argument('--list-failed', action='store_true',
                        help='Dumpa la tabella failed_messages dello state.db '
                             'in JSON (stdout o file). Non richiede credenziali.')
    parser.add_argument('--list-failed-output', type=Path, default=None,
                        help='Con --list-failed, salva il JSON nel path '
                             'indicato (default: stdout).')
    parser.add_argument('--exclude-failed', action='store_true',
                        help='Durante l\'export, salta i gid/mid presenti '
                             'nella tabella failed_messages dello state.db.')
    parser.add_argument('--exclude-from', type=Path, default=None,
                        help='Durante l\'export, salta i gid/mid elencati nel '
                             'JSON indicato (formato output di --list-failed).')
    parser.add_argument('--doctor', action='store_true',
                        help='Health-check struttura: enumera archivi/cartelle e '
                             'segnala OGNI errore di accesso (cartelle non '
                             'raggiungibili) che l\'export ignora in silenzio. '
                             'Richiede credenziali + --output (per i log).')
    parser.add_argument('--doctor-output', type=Path, default=None,
                        help='Con --doctor, salva il report JSON nel path indicato.')
    parser.add_argument('--reconcile', action='store_true',
                        help='Riconciliazione SOLO da state.db (no server): '
                             'atteso vs esportato vs fallito vs mancante, per '
                             'archivio e cartella. Non richiede credenziali.')
    parser.add_argument('--reconcile-output', type=Path, default=None,
                        help='Con --reconcile, salva il report JSON nel path '
                             'indicato.')
    parser.add_argument('--retry-failed', action='store_true',
                        help='Ri-scarica SOLO i messaggi in failed_messages '
                             '(recupera i fallimenti transitori: rete, '
                             'IncompleteRead, 500 temporanei). Su successo li '
                             'rimuove dalla tabella.')
    parser.add_argument('--retry-skip-permanent', action='store_true',
                        help='Con --retry-failed, salta i fallimenti permanenti '
                             '(messaggi corrotti lato MailStore: HTTP 500 '
                             '"could not be entirely retrieved").')
    parser.add_argument('--reset-state', action='store_true',
                        help='Azzera lo state.db (resume/dedup/failed/conteggi) '
                             'facendo PRIMA un backup timestampato. NON tocca i '
                             '.eml. Richiede --output. Un nuovo export ripartirà '
                             'da zero (possibili duplicati se i .eml ci sono già).')
    args = parser.parse_args()
    search_err = validate_search_args(args)
    if search_err:
        parser.error(search_err)

    # Carica .env (CLI args hanno priorità su env)
    env = load_env_file(args.env_file)
    env_host = env.get('MAILSTORE_HOST')
    env_port = env.get('MAILSTORE_PORT')
    env_user = env.get('MAILSTORE_USER')
    env_pass = env.get('MAILSTORE_PASSWORD')
    env_token = env.get('MAILSTORE_TOKEN')
    env_output = env.get('MAILSTORE_OUTPUT')
    env_workers = env.get('MAILSTORE_WORKERS')
    env_archives = env.get('MAILSTORE_ARCHIVES')  # comma-separated

    eff_host = args.host or env_host
    eff_port = args.port or (int(env_port) if env_port else None)
    eff_username = args.username or env_user
    eff_password = args.password or env_pass
    eff_token = args.token or env_token
    eff_output = args.output or (Path(env_output) if env_output else None)
    eff_workers = args.workers if args.workers != 32 else (
        int(env_workers) if env_workers else 32)
    eff_archives = list(args.archive) if args.archive else (
        [s.strip() for s in env_archives.split(',') if s.strip()]
        if env_archives else [])

    # --scan-tmp: dry-run filesystem-only, no credenziali necessarie.
    if args.scan_tmp:
        if eff_output is None:
            print('ERROR: --scan-tmp richiede --output (o MAILSTORE_OUTPUT in .env)',
                  file=sys.stderr)
            sys.exit(2)
        root = eff_output.expanduser().resolve()
        if not root.exists():
            print(f'ERROR: directory non esiste: {root}', file=sys.stderr)
            sys.exit(2)
        count = _scan_orphan_tmp(root, args.scan_tmp_output)
        # exit code: 0 se nessun orfano, 1 se trovati (utile per script)
        sys.exit(0 if count == 0 else 1)

    # --list-failed: dumpa la tabella failed_messages dello state.db. Solo
    # filesystem (lettura DB), no credenziali API.
    if args.list_failed:
        if eff_output is None:
            print('ERROR: --list-failed richiede --output (per trovare lo state.db)',
                  file=sys.stderr)
            sys.exit(2)
        root = eff_output.expanduser().resolve()
        state_dir = root / '.mailstore_webapi_export'
        db_path = state_dir / 'state.db'
        if not db_path.exists():
            print(f'ERROR: state.db non trovato in {db_path}', file=sys.stderr)
            sys.exit(2)
        state = WebApiStateDB(db_path)
        count = _dump_failed_messages(state, args.list_failed_output)
        sys.exit(0 if count == 0 else 1)

    # --reconcile: report di riconciliazione SOLO da state.db. No credenziali.
    if args.reconcile:
        if eff_output is None:
            print('ERROR: --reconcile richiede --output (per trovare lo state.db)',
                  file=sys.stderr)
            sys.exit(2)
        root = eff_output.expanduser().resolve()
        db_path = root / '.mailstore_webapi_export' / 'state.db'
        if not db_path.exists():
            print(f'ERROR: state.db non trovato in {db_path}', file=sys.stderr)
            sys.exit(2)
        state = WebApiStateDB(db_path)
        run_reconcile(state, args.reconcile_output)
        sys.exit(0)

    # --reset-state: azzera lo state.db (con backup). Solo filesystem, no creds.
    if args.reset_state:
        if eff_output is None:
            print('ERROR: --reset-state richiede --output', file=sys.stderr)
            sys.exit(2)
        root = eff_output.expanduser().resolve()
        backup = reset_state_db(root)
        if backup is None:
            print(f'Nessuno state.db da azzerare in '
                  f'{root / ".mailstore_webapi_export"}')
        else:
            print(f'{sym("✓", "OK")} state.db azzerato. Backup: {backup}')
            print('NB: i .eml NON sono stati toccati. Un nuovo export ripartirà '
                  'da zero; se i .eml ci sono già verranno creati duplicati '
                  '(_1, _2). Per un restart davvero pulito usa una cartella '
                  'di output nuova/vuota.')
        sys.exit(0)

    has_creds = bool(eff_token) or bool(eff_username)
    # In modalità --analyze --analyze-all, gli archivi vengono presi dopo il login.
    # In --benchmark, basta avere le credenziali — output e archivi opzionali.
    if args.benchmark:
        if eff_output is None:
            eff_output = Path.cwd() / 'mailstore_webapi_export'  # solo per state/log
        missing = not has_creds
    elif args.analyze and args.analyze_all:
        if eff_output is None:
            eff_output = Path.cwd() / 'mailstore_analysis_output'
        missing = not has_creds
    elif args.doctor or args.retry_failed:
        # Servono credenziali + output (per state.db/log), ma NON gli archivi:
        # doctor controlla tutti gli archivi, retry-failed legge failed_messages.
        missing = not has_creds or eff_output is None
    else:
        missing = not has_creds or eff_output is None or not eff_archives
    use_wizard = args.interactive or (
        missing and not args.no_interactive and _is_interactive_tty()
    )

    if env:
        print(f'.env caricato: {len(env)} variabili '
              f'({", ".join(k for k in env if not k.endswith("PASSWORD"))})')

    username = None
    password = None
    token = None

    if use_wizard:
        cfg = run_wizard({
            'host': eff_host, 'port': eff_port,
            'username': eff_username, 'password': eff_password,
            'output': str(eff_output) if eff_output else None,
            'workers': eff_workers,
            'dedup_message_id': args.dedup_message_id,
            'split_by_year': args.split_by_year,
        })
        host = cfg['host']; port = cfg['port']
        username = cfg['username']; password = cfg['password']
        output_root = Path(cfg['output'])
        archives = cfg['archives']
        workers = cfg['workers']
        folder_exclude = cfg['folder_exclude']
        folder_include = cfg['folder_include']
        dedup = cfg['dedup_message_id']
        split_by_year = cfg['split_by_year']
    else:
        if missing:
            print('ERRORE: servono (--user [--password] OPPURE --token) + '
                  '--output + almeno un --archive in modalità non interattiva. '
                  '(Puoi anche usare un file .env)', file=sys.stderr)
            sys.exit(2)
        host = eff_host or '127.0.0.1'
        port = eff_port or 8462
        token = eff_token
        username = eff_username
        password = eff_password
        if username and not password:
            if _is_interactive_tty():
                password = ask_password(f'Password per {username}@{host}')
            else:
                print('ERRORE: password mancante e nessun TTY.',
                      file=sys.stderr)
                sys.exit(2)
        output_root = eff_output
        archives = eff_archives
        workers = eff_workers
        folder_exclude = args.exclude_folder
        folder_include = args.include_folder
        dedup = args.dedup_message_id
        split_by_year = args.split_by_year

    output_root = output_root.expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    if IS_MACOS:
        marker = output_root / '.metadata_never_index'
        if not marker.exists():
            try:
                marker.touch()
            except OSError:
                pass

    state_dir = output_root / '.mailstore_webapi_export'
    state_dir.mkdir(exist_ok=True)
    db_path = state_dir / 'state.db'
    log_path = state_dir / f'export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.log'

    logger = setup_logging(log_path)
    logger.info('=' * 60)
    logger.info(f'Avvio export Web API: host={host}:{port} '
                f'archives={len(archives)} workers={workers} output={output_root}')
    logger.info('Piattaforma: %s | Python %s', sys.platform,
                sys.version.split()[0])
    if os.name == 'nt':
        logger.info('Windows rilevato: se vedi righe "[WRITE] FALLITA" con '
                    'WinError 32/5, è un lock di Defender/antivirus o di un '
                    'agente di sync (OneDrive) sulla cartella di output. '
                    'Aggiungi la cartella alle ESCLUSIONI dell\'antivirus e '
                    'disattiva la sync su quella cartella. Cerca i marcatori '
                    '[WRITE] nel log per il dettaglio.')

    # Cleanup .eml.tmp orfani da run precedenti: open('wb') li sovrascriverebbe
    # solo se non lockati, e con 48 worker il rumore in log esplode. Meglio
    # ripulire ora (best-effort) — i file rimasti lockati verranno skippati.
    _cleanup_orphan_tmp(output_root, logger)

    base_url = f'https://{host}:{port}'
    client = WebClient(base_url, token=token, username=username,
                       password=password, verify_tls=False)

    # In analyze mode possiamo skippare la selezione e usare tutti gli archivi
    if args.analyze and args.analyze_all:
        try:
            all_arc = client.get_archives()
            # Skip archivi vuoti (containsFolders: false): API ritorna 404 sulle
            # cartelle di archivi senza messaggi.
            archives = [a['name'] for a in all_arc if a.get('containsFolders')]
            skipped = len(all_arc) - len(archives)
            print(f'Analisi globale: {len(archives)} archivi non vuoti '
                  f'(skip {skipped} vuoti su {len(all_arc)} totali).')
        except AuthExpired:
            print(f'{sym("✗", "X")} Autenticazione fallita.', file=sys.stderr)
            sys.exit(2)
        except ApiError as e:
            print(f'{sym("✗", "X")} API error: {e}', file=sys.stderr)
            sys.exit(2)

    state = WebApiStateDB(db_path)

    include_re = [re.compile(p) for p in folder_include]
    exclude_re = [re.compile(p) for p in folder_exclude]

    # Signal handling
    stop_event = threading.Event()
    warn = sym('⚠', '!')
    def handle_sig(signum, frame):
        if not stop_event.is_set():
            print(f'\n\n{warn}  Interruzione richiesta, completo l\'operazione in corso e chiudo...\n',
                  file=sys.stderr)
            stop_event.set()
        else:
            print(f'\n{warn}  Seconda interruzione, exit forzato.\n', file=sys.stderr)
            os._exit(130)
    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    # Circuit breaker per le scritture (vedi --max-write-failures).
    write_guard = WriteFailureGuard(args.max_write_failures, stop_event, logger)

    # === BENCHMARK MODE ===
    if args.benchmark:
        bench_json = args.benchmark_output or (
            Path.cwd() / f'mailstore_benchmark_'
                         f'{datetime.now().strftime("%Y%m%d_%H%M%S")}.json')
        try:
            client._ensure_token()
        except AuthExpired as e:
            print(f'{sym("✗", "X")} Login fallito: {e.message}', file=sys.stderr)
            sys.exit(2)

        # Determina cartella di test
        if args.benchmark_folder:
            parts = args.benchmark_folder.split('/', 1)
            bench_archive = parts[0]
            bench_folder = parts[1] if len(parts) > 1 else ''
        else:
            # Auto-detect: pesca la prima cartella >= benchmark_samples
            print('Auto-detect della cartella di test (cerco la prima con '
                  f'>= {args.benchmark_samples} messaggi)...')
            candidates = archives if archives else [
                a['name'] for a in client.get_archives() if a.get('containsFolders')
            ]
            try:
                bench_archive, bench_folder, total = _pick_benchmark_folder(
                    client, candidates, args.benchmark_samples, logger)
                print(f'Trovata: {bench_archive}/{bench_folder} '
                      f'({total} messaggi totali)')
            except RuntimeError as e:
                print(f'{sym("✗", "X")} {e}', file=sys.stderr)
                sys.exit(2)

        try:
            worker_list = [int(x.strip()) for x in
                           args.benchmark_workers.split(',') if x.strip()]
        except ValueError:
            print('ERRORE: --benchmark-workers deve essere CSV di interi',
                  file=sys.stderr)
            sys.exit(2)

        run_benchmark(client, bench_archive, bench_folder,
                      args.benchmark_samples, worker_list, bench_json, logger)
        return

    # === ANALYZE MODE ===
    if args.analyze:
        json_path = args.analyze_output or (
            output_root / f'mailstore_analysis_'
                          f'{datetime.now().strftime("%Y%m%d_%H%M%S")}.json')
        # I worker per analyze sono più conservativi: la search-cache di
        # MailStore satura facilmente con >8 search concorrenti.
        analyze_workers = min(workers, 8)
        if analyze_workers != workers:
            logger.info(f'Workers ridotti per analyze: {workers} -> '
                        f'{analyze_workers} (limite cache search MailStore)')
        logger.info(f'ANALYZE MODE: workers={analyze_workers} '
                    f'archives={len(archives)} output={json_path}')
        try:
            client._ensure_token()  # login se serve
        except AuthExpired as e:
            print(f'{sym("✗", "X")} Login fallito: {e.message}', file=sys.stderr)
            sys.exit(2)
        run_analyze(client, archives, analyze_workers, output_root,
                    stop_event, logger, json_path, include_re, exclude_re)
        return

    # === DOCTOR MODE ===
    if args.doctor:
        try:
            client._ensure_token()
        except AuthExpired as e:
            print(f'{sym("✗", "X")} Login fallito: {e.message}', file=sys.stderr)
            sys.exit(2)
        logger.info('DOCTOR MODE: archives=%s', archives or 'ALL')
        n_err = run_doctor(client, archives, logger,
                           json_out=args.doctor_output, stop_event=stop_event)
        # exit code: 0 se tutto raggiungibile, 1 se ci sono errori di accesso
        sys.exit(0 if n_err == 0 else 1)

    # === RETRY-FAILED MODE ===
    if args.retry_failed:
        try:
            client._ensure_token()
        except AuthExpired as e:
            print(f'{sym("✗", "X")} Login fallito: {e.message}', file=sys.stderr)
            sys.exit(2)
        retry_cfg = {'workers': workers, 'dedup_message_id': dedup,
                     'split_by_year': split_by_year,
                     'years': set(), 'months': set(),
                     'excluded_keys': set(), 'known_total': False,
                     'write_guard': write_guard}
        archive_filter = set(archives) if archives else None
        logger.info('RETRY-FAILED MODE: archives=%s skip_permanent=%s',
                    archive_filter or 'ALL', args.retry_skip_permanent)
        run_retry_failed(client, state, output_root, retry_cfg, logger,
                         stop_event, archive_filter=archive_filter,
                         skip_permanent=args.retry_skip_permanent,
                         workers=workers)
        return

    # Skip-list: unione di failed_messages (se --exclude-failed) e JSON esterno
    excluded_keys: set[str] = set()
    if args.exclude_failed:
        excluded_keys |= state.get_failed_keys()
        logger.info('--exclude-failed: %d gid/mid in skip-list da state.db',
                    len(excluded_keys))
    if args.exclude_from:
        loaded = _load_excluded_from_json(args.exclude_from)
        excluded_keys |= loaded
        logger.info('--exclude-from %s: +%d gid/mid (totale skip-list: %d)',
                    args.exclude_from, len(loaded), len(excluded_keys))

    # Filtro per RANGE di data esplicito (--date-from/--date-to). Ha la
    # precedenza su --year/--month (vedi _build_date_intervals).
    date_from = date_to = None
    if args.date_from or args.date_to:
        try:
            if args.date_from:
                date_from = datetime.strptime(args.date_from, '%Y-%m-%d')
            if args.date_to:
                date_to = datetime.strptime(args.date_to, '%Y-%m-%d').replace(
                    hour=23, minute=59, second=59)
        except ValueError:
            print('ERRORE: --date-from/--date-to devono essere in formato '
                  'YYYY-MM-DD', file=sys.stderr)
            sys.exit(2)
        if date_from and date_to and date_from > date_to:
            print('ERRORE: --date-from è successivo a --date-to', file=sys.stderr)
            sys.exit(2)

    cfg = {'workers': workers, 'dedup_message_id': dedup,
           'split_by_year': split_by_year,
           'years': set(args.year or []),
           'months': set(args.month or []),
           'date_from': date_from, 'date_to': date_to,
           'excluded_keys': excluded_keys,
           'known_total': bool(args.count_first),
           'write_guard': write_guard}
    cfg['date_intervals'] = _build_date_intervals(
        cfg['years'], cfg['months'], date_from, date_to)
    if cfg['date_intervals']:
        if date_from or date_to:
            logger.info('Filtro RANGE data: %s -> %s (scarico diretto per '
                        'finestra)', date_from or 'inizio', date_to or 'fine')
            if cfg['years'] or cfg['months']:
                logger.info('NB: --date-from/--date-to ha la precedenza su '
                            '--year/--month (ignorati).')
        else:
            logger.info('Filtro periodo: anni=%s mesi=%s (scarico diretto per '
                        'finestra)', sorted(cfg['years']) or 'tutti',
                        sorted(cfg['months']) or 'tutti')
    elif cfg['months']:
        logger.info('Filtro periodo: soli mesi=%s (scansione per-item)',
                    sorted(cfg['months']))

    # === SEARCH MODE (cerca una parola ed esporta solo i match) ===
    # Sta DOPO il parsing di periodo/skip-list: la ricerca applica gli stessi
    # filtri dell'export (--year/--month/--date-from/--date-to,
    # --exclude-failed/--exclude-from, --include/--exclude-folder).
    if args.search is not None:
        scope = search_scope_from_args(args)
        if not any(scope.values()):
            print('ERRORE: --search con tutti i campi esclusi: non resta '
                  'nulla in cui cercare.', file=sys.stderr)
            sys.exit(2)
        try:
            client._ensure_token()
        except AuthExpired as e:
            print(f'{sym("✗", "X")} Login fallito: {e.message}', file=sys.stderr)
            sys.exit(2)
        except ApiError as e:
            print(f'{sym("✗", "X")} Server non raggiungibile: {e.message}',
                  file=sys.stderr)
            sys.exit(2)
        logger.info('SEARCH MODE: query=%r preview=%s archives=%d scope=%s',
                    args.search, args.search_preview, len(archives), scope)
        summary = run_search(client, archives, args.search, scope,
                             output_root, state, cfg, stop_event, logger,
                             include_re, exclude_re, workers=workers,
                             preview_only=args.search_preview,
                             json_out=args.search_output)
        sys.exit(_search_exit_code(summary))

    progress = Progress()
    progress.start()

    # Optional pre-count: fixes the progress-bar total before downloading.
    if args.count_first:
        print('Pre-conteggio messaggi (la barra avrà un totale fisso)…')
        try:
            grand = precount(client, archives, workers, stop_event, logger,
                             progress, include_re, exclude_re,
                             years=cfg['years'], months=cfg['months'],
                             date_intervals=cfg['date_intervals'])
            has_filter = cfg['date_intervals'] or cfg['months']
            label = ' (filtrato per data)' if has_filter else ''
            print(f'  totale da scaricare{label}: {grand:,} messaggi')
        except AuthExpired:
            print(f'{sym("✗", "X")} Autenticazione fallita.', file=sys.stderr)
            sys.exit(2)

    t0 = time.time()
    aborted_auth = False
    try:
        # Pool di download condiviso, riusato attraverso tutti gli archivi/cartelle
        with ThreadPoolExecutor(max_workers=workers,
                                 thread_name_prefix='dl') as download_pool:
            for archive in archives:
                if stop_event.is_set():
                    break
                try:
                    export_archive(client, archive, output_root, state,
                                   progress, cfg, stop_event, logger,
                                   include_re, exclude_re,
                                   download_pool=download_pool)
                except AuthExpired:
                    logger.error('Autenticazione fallita durante l\'export.')
                    aborted_auth = True
                    stop_event.set()
                    break
                except Exception as e:
                    logger.exception(f'Errore su archivio {archive!r}: {e}')
    finally:
        progress.stop()

    elapsed = time.time() - t0
    stats = state.api_stats()
    print()
    print('=' * 60)
    print('REPORT FINALE')
    print('=' * 60)
    print(f'Tempo totale:          {elapsed/60:,.1f} minuti ({elapsed:,.0f}s)')
    print(f'Cartelle processate:   {progress.done_folders}/{progress.total_folders}')
    print(f'Messaggi esportati:    {progress.done_msgs:,}')
    print(f'Messaggi saltati:      {progress.skipped_msgs:,}')
    print(f'  • già esportati:     {progress.skip_resume:,} (resume da state.db)')
    print(f'  • duplicati Msg-ID:  {progress.skip_dedup:,} (--dedup-message-id)')
    print(f'  • in skip-list:      {progress.skip_excluded:,} (--exclude-failed/--exclude-from)')
    print(f'  • .tmp orfani:       {progress.skip_tmp:,} (lock/crash precedente)')
    if progress.skip_filter:
        print(f'Esclusi da filtro anno/mese: {progress.skip_filter:,}')
    print(f'Messaggi falliti:      {progress.failed_msgs:,}')
    print(f'Volume in DB:          {stats["total_size"] / (1024**3):,.2f} GB '
          f'({stats["count"]:,} email)')
    rate = progress.done_msgs / elapsed if elapsed else 0
    print(f'Velocità media:        {rate:,.0f} msg/s')
    print(f'Log:                   {log_path}')
    print(f'State DB:              {db_path}')
    print()
    if aborted_auth:
        print(f'{warn}  Autenticazione fallita. Verifica credenziali e rilancia '
              f'(lo state.db riprende da dove si era fermato).')
    elif write_guard.tripped:
        print(f'{warn}  STOP per scritture bloccate: {write_guard.total} '
              f'fallimenti di scrittura (≥{write_guard.threshold} consecutivi).')
        print(f'   La cartella di output è inaccessibile. Su Windows con disco '
              f'esterno controlla: disco non in sola-lettura/disconnesso, '
              f'filesystem NTFS (non exFAT/FAT), antivirus/ransomware-protection.')
        print(f'   Sistemato il problema, rilancia (resume) o usa --retry-failed.')
    elif stop_event.is_set():
        print(f'{warn}  Export interrotto. Rilancia lo stesso comando per riprendere.')
    else:
        print(f'{sym("✓", "OK")}  Export completato.')
    logger.info('Export terminato.')


if __name__ == '__main__':
    main()
