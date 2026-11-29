# -*- coding: utf-8 -*-
"""Google Drive synchronizace pro Písaře.

OAuth používá desktopový Installed App flow s lokálním callbackem.
Google knihovny se importují líně, aby Písař fungoval i bez cloudových závislostí.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
MIME_TYPE = "application/octet-stream"
MAX_DOCUMENT_BYTES = 150 * 1024 * 1024

# OAuth klient je součástí aplikace VLČR Internet.
# Jednorázově sem vložte hodnoty z OAuth Client ID typu Desktop app, které
# používá vaše instalace. Koncový uživatel žádný JSON nevybírá.
# U desktopových OAuth klientů nelze client_secret považovat za skutečné
# tajemství; bezpečnost stojí na OAuth souhlasu a omezení oprávnění.
EMBEDDED_OAUTH_CLIENT_CONFIG = {
    "installed": {
        "client_id": "VLOZTE_CLIENT_ID.apps.googleusercontent.com",
        "project_id": "vlcr-internet",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
        "client_secret": "VLOZTE_CLIENT_SECRET",
        "redirect_uris": ["http://localhost"],
    }
}


def get_embedded_oauth_config() -> dict:
    """Vrátí vloženou OAuth konfiguraci; volitelný resource JSON je součástí balíčku."""
    embedded = EMBEDDED_OAUTH_CLIENT_CONFIG
    installed = embedded.get("installed", {}) if isinstance(embedded, dict) else {}
    client_id = str(installed.get("client_id", ""))
    client_secret = str(installed.get("client_secret", ""))
    if (client_id and client_secret and not client_id.startswith("VLOZTE_")
            and not client_secret.startswith("VLOZTE_")):
        return embedded

    # Alternativa pro build systémy: přibalit client_secret.json jako interní
    # resource aplikace. UI nikdy nenabízí jeho výběr ani změnu uživatelem.
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    bundled_path = os.path.join(base, "client_secret.json")
    if os.path.isfile(bundled_path):
        try:
            with open(bundled_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if isinstance(payload, dict) and isinstance(payload.get("installed"), dict):
                return payload
        except Exception as exc:
            raise RuntimeError(f"Interní OAuth konfigurace aplikace je poškozená: {exc}") from exc

    raise RuntimeError(
        "Aplikace VLČR Internet nemá vloženou OAuth konfiguraci. "
        "Správce aplikace musí doplnit EMBEDDED_OAUTH_CLIENT_CONFIG v modulu "
        "pisar_google_drive.py (nebo přibalit client_secret.json při sestavení aplikace)."
    )


class DriveVersionConflict(RuntimeError):
    """Soubor se od poslední synchronizace změnil na Google Drive."""


class GoogleDriveClient:
    def __init__(self, client_config: Optional[dict], token_file: str):
        self.client_config = client_config or get_embedded_oauth_config()
        if not isinstance(self.client_config, dict) or not isinstance(self.client_config.get("installed"), dict):
            raise RuntimeError("Interní OAuth konfigurace aplikace není platná pro Desktop app.")
        self.token_file = os.path.abspath(token_file)

    @staticmethod
    def _dependencies():
        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from google_auth_oauthlib.flow import InstalledAppFlow
            from googleapiclient.discovery import build
            from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
        except ImportError as exc:
            raise RuntimeError(
                "Chybí knihovny Google Drive. Nainstalujte závislosti příkazem:\n"
                "python -m pip install -r requirements-cloud.txt"
            ) from exc
        return Request, Credentials, InstalledAppFlow, build, MediaFileUpload, MediaIoBaseDownload

    def authenticate(self) -> str:
        """Přihlásí uživatele, obnoví token a vrátí e-mail účtu."""
        Request, Credentials, InstalledAppFlow, build, _Upload, _Download = self._dependencies()
        os.makedirs(os.path.dirname(self.token_file), exist_ok=True)
        creds = None
        if os.path.isfile(self.token_file):
            try:
                creds = Credentials.from_authorized_user_file(self.token_file, [DRIVE_SCOPE])
            except Exception:
                creds = None

        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                # Například OAuth token z testovací aplikace po expiraci 7 dní.
                creds = None
        if not creds or not creds.valid:
            flow = InstalledAppFlow.from_client_config(
                self.client_config,
                scopes=[DRIVE_SCOPE],
            )
            # Port 0 vybere volný lokální port; prohlížeč zobrazí oficiální Google OAuth.
            creds = flow.run_local_server(
                host="127.0.0.1",
                port=0,
                open_browser=True,
                authorization_prompt_message="Otevírám přihlášení Google v prohlížeči…",
                success_message="Přihlášení dokončeno. Toto okno můžete zavřít a vrátit se do Písaře.",
            )

        with open(self.token_file, "w", encoding="utf-8") as token:
            token.write(creds.to_json())
        try:
            os.chmod(self.token_file, 0o600)
        except OSError:
            pass

        service = build("drive", "v3", credentials=creds, cache_discovery=False)
        about = service.about().get(fields="user(emailAddress)").execute()
        return (about.get("user") or {}).get("emailAddress") or "Google účet"

    def _service(self):
        Request, Credentials, _Flow, build, _Upload, _Download = self._dependencies()
        if not os.path.isfile(self.token_file):
            raise RuntimeError("Nejste přihlášeni ke Google Drive. Použijte nabídku VLČR Internet → Přihlásit se do aplikace VLČR Internet.")
        creds = Credentials.from_authorized_user_file(self.token_file, [DRIVE_SCOPE])
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(self.token_file, "w", encoding="utf-8") as token:
                token.write(creds.to_json())
            try:
                os.chmod(self.token_file, 0o600)
            except OSError:
                pass
        if not creds or not creds.valid:
            raise RuntimeError("Přihlášení ke Google Drive vypršelo. Znovu se připojte přes nabídku Cloud.")
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    def list_pisar_files(self) -> list[dict]:
        """Vrátí .vlcr soubory v Mém disku i soubory sdílené s přihlášeným uživatelem."""
        service = self._service()
        output: list[dict] = []
        page_token = None
        while True:
            response = service.files().list(
                q="trashed = false and name contains '.vlcr'",
                corpora="user",
                spaces="drive",
                pageSize=1000,
                pageToken=page_token,
                orderBy="modifiedTime desc",
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
                fields=(
                    "nextPageToken,files(id,name,mimeType,size,modifiedTime,version,webViewLink,"
                    "capabilities(canEdit,canShare))"
                ),
            ).execute()
            output.extend(response.get("files", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                break
        return output

    def get_file_metadata(self, file_id: str) -> dict:
        service = self._service()
        return service.files().get(
            fileId=file_id,
            supportsAllDrives=True,
            fields=(
                "id,name,mimeType,size,modifiedTime,version,webViewLink,"
                "capabilities(canEdit,canShare)"
            ),
        ).execute()

    def upload_file(
        self,
        local_path: str,
        file_id: Optional[str] = None,
        expected_version: Optional[str] = None,
    ) -> dict:
        """Vytvoří soubor, nebo aktualizuje existující při shodě revize."""
        from googleapiclient.http import MediaFileUpload

        service = self._service()
        local_path = os.path.abspath(local_path)
        if not os.path.isfile(local_path):
            raise RuntimeError(f"Lokální dokument neexistuje: {local_path}")

        media = MediaFileUpload(
            local_path,
            mimetype=MIME_TYPE,
            resumable=True,
            chunksize=8 * 1024 * 1024,
        )
        body = {"name": Path(local_path).name, "mimeType": MIME_TYPE}
        fields = "id,name,mimeType,modifiedTime,version,webViewLink,capabilities(canEdit,canShare)"

        if file_id:
            remote = self.get_file_metadata(file_id)
            if expected_version is None:
                raise DriveVersionConflict(
                    "KONFLIKT: U tohoto dokumentu není známá poslední cloudová revize. "
                    "Otevřete jej znovu přes dlaždici Otevřít sdílený dokument, aby Písař načetl aktuální verzi."
                )
            if str(remote.get("version")) != str(expected_version):
                raise DriveVersionConflict(
                    "KONFLIKT: Dokument byl mezitím změněn jiným uživatelem. "
                    "Lokální kopii jsem ponechal a cloudovou verzi nepřepsal. "
                    "Zkontrolujte aktualizace z cloudu a rozhodněte, kterou verzi použít."
                )
            capabilities = remote.get("capabilities") or {}
            if capabilities.get("canEdit") is False:
                raise RuntimeError("K tomuto sdílenému dokumentu máte pouze oprávnění pro čtení.")
            return service.files().update(
                fileId=file_id,
                body={"name": Path(local_path).name},
                media_body=media,
                supportsAllDrives=True,
                fields=fields,
            ).execute()

        return service.files().create(
            body=body,
            media_body=media,
            fields=fields,
        ).execute()

    def download_file(self, file_id: str, destination: str) -> dict:
        """Stáhne soubor atomicky; při chybě zůstane původní lokální soubor zachován."""
        from googleapiclient.http import MediaIoBaseDownload

        service = self._service()
        metadata = self.get_file_metadata(file_id)
        remote_size = int(metadata.get("size") or 0)
        if remote_size > MAX_DOCUMENT_BYTES:
            raise RuntimeError(
                f"Soubor má {remote_size} bajtů a překračuje limit Písaře ({MAX_DOCUMENT_BYTES} bajtů)."
            )
        destination = os.path.abspath(destination)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".pisar-drive-", suffix=".tmp",
                                         dir=os.path.dirname(destination))
        try:
            with os.fdopen(fd, "wb") as handle:
                request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
                downloader = MediaIoBaseDownload(handle, request, chunksize=8 * 1024 * 1024)
                done = False
                while not done:
                    _status, done = downloader.next_chunk()
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        except Exception:
            try:
                os.remove(temporary)
            except OSError:
                pass
            raise
        return {"path": destination, "metadata": metadata}

    def share_file(self, file_id: str, email: str, role: str = "writer") -> dict:
        """Nasdílí dokument konkrétní e-mailové adrese (editor nebo čtenář)."""
        service = self._service()
        role = role if role in ("writer", "reader") else "writer"
        service.permissions().create(
            fileId=file_id,
            body={"type": "user", "role": role, "emailAddress": email.strip()},
            sendNotificationEmail=True,
            supportsAllDrives=True,
            fields="id,type,role,emailAddress",
        ).execute()
        return self.get_file_metadata(file_id)
