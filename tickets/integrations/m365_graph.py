import requests
import msal
from django.conf import settings
import base64
import mimetypes
from pathlib import Path

GRAPH_BASE = "https://graph.microsoft.com/v1.0"


def get_app_token() -> str:
    tenant_id = settings.M365_TENANT_ID
    client_id = settings.M365_CLIENT_ID
    client_secret = settings.M365_CLIENT_SECRET

    if not (tenant_id and client_id and client_secret):
        raise RuntimeError("Missing M365_* settings. Check your .env and settings.py.")

    app = msal.ConfidentialClientApplication(
        client_id=client_id,
        authority=f"https://login.microsoftonline.com/{tenant_id}",
        client_credential=client_secret,
    )

    result = app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
    if "access_token" not in result:
        raise RuntimeError(f"Failed to get token: {result}")

    return result["access_token"]


def graph_get(path: str, params: dict | None = None) -> dict:
    token = get_app_token()
    headers = {"Authorization": f"Bearer {token}"}

    r = requests.get(f"{GRAPH_BASE}{path}", headers=headers, params=params, timeout=30)
    r.raise_for_status()
    return r.json()

def list_inbox_messages(mailbox: str, since_iso: str | None, top: int = 25) -> list[dict]:
    params = {
        "$top": top,
        "$select": "id,subject,from,toRecipients,ccRecipients,receivedDateTime,conversationId,body,internetMessageId",
        "$orderby": "receivedDateTime asc",
    }
    if since_iso:
        # Only messages received AFTER the cursor time
        params["$filter"] = f"receivedDateTime gt {since_iso}"

    data = graph_get(f"/users/{mailbox}/mailFolders/Inbox/messages", params=params)
    return data.get("value", [])

def list_message_attachments(mailbox: str, message_id: str) -> list[dict]:
    data = graph_get(f"/users/{mailbox}/messages/{message_id}/attachments")
    return data.get("value", [])

def send_mail(
    mailbox: str,
    to_email: str,
    subject: str,
    html_body: str,
    cc_emails: list[str] | None = None,
    inline_images: list[dict] | None = None,
):
    token = get_app_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    message = {
        "subject": subject,
        "body": {"contentType": "HTML", "content": html_body},
        "toRecipients": [{"emailAddress": {"address": to_email}}],
    }

    if cc_emails:
        message["ccRecipients"] = [{"emailAddress": {"address": e}} for e in cc_emails if e]

    # Inline images via CID
    if inline_images:
        attachments = []
        for img in inline_images:
            file_path = Path(img["path"])
            if not file_path.exists():
                continue

            content_type, _ = mimetypes.guess_type(str(file_path))
            content_type = content_type or "application/octet-stream"

            content_bytes = base64.b64encode(file_path.read_bytes()).decode("ascii")

            attachments.append({
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": img.get("name") or file_path.name,
                "contentType": content_type,
                "contentBytes": content_bytes,
                "isInline": True,
                "contentId": img["content_id"],
            })

        if attachments:
            message["attachments"] = attachments

    payload = {"message": message, "saveToSentItems": True}

    url = f"{GRAPH_BASE}/users/{mailbox}/sendMail"
    r = requests.post(url, headers=headers, json=payload, timeout=30)
    r.raise_for_status()
