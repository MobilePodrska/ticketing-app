from django.core.management.base import BaseCommand
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils.dateparse import parse_datetime
from django.utils import timezone

from tickets.models import Ticket, TicketComment, IngestState, Contact
from django.core.files.base import ContentFile
from tickets.models import TicketAttachment
from tickets.integrations.m365_graph import list_inbox_messages

from datetime import timezone as dt_timezone
from datetime import timedelta

from bs4 import BeautifulSoup

import bleach

import re
import base64
from tickets.integrations.m365_graph import list_message_attachments

def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")

    # remove scripts/styles
    for tag in soup(["script", "style"]):
        tag.decompose()

    text = soup.get_text("\n")
    # malo čišćenja
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    return "\n".join(lines)

def sanitize_html(html: str) -> str:
    allowed_tags = bleach.sanitizer.ALLOWED_TAGS.union({
        "p", "br", "div", "span", "table", "tbody", "tr", "td",
        "strong", "em", "u", "ul", "ol", "li", "blockquote",
        "img", "a", "hr"
    })
    allowed_attrs = {
        **bleach.sanitizer.ALLOWED_ATTRIBUTES,
        "a": {"href", "title", "target", "rel"},
        "img": {"src", "alt", "width", "height", "style"},
        "div": {"style"},
        "span": {"style"},
        "td": {"style", "colspan", "rowspan"},
        "table": {"style", "cellpadding"},
    }

    cleaned = bleach.clean(
        html,
        tags=allowed_tags,
        attributes=allowed_attrs,
        protocols=["http", "https", "mailto", "cid"],
        strip=True,
    )

    def set_link_attrs(attrs, new=False):
        # attrs je dict atributa za <a>
        attrs[(None, "target")] = "_blank"
        # rel je važan za sigurnost kad otvaraš novi tab
        existing_rel = attrs.get((None, "rel"), "")
        rel_parts = set(existing_rel.split()) if existing_rel else set()
        rel_parts.update({"noopener", "noreferrer"})
        attrs[(None, "rel")] = " ".join(sorted(rel_parts))
        return attrs

    return bleach.linkify(cleaned, callbacks=[set_link_attrs])

def attach_inline_images_and_rewrite_cids(*, mailbox: str, msg_id: str, comment: TicketComment) -> None:
    """
    Fetch attachments for a message. If there are inline (CID) images, store them and rewrite
    cid: links in comment.body_html -> /media/... URLs.
    """
    if not comment.body_html or not msg_id:
        return

    # Find cid references like: <img src="cid:abc123">
    cid_matches = re.findall(r'src=["\']cid:(.+?)["\']', comment.body_html, flags=re.IGNORECASE)
    if not cid_matches:
        return

    atts = list_message_attachments(mailbox=mailbox, message_id=msg_id)
    cid_to_url = {}

    for a in atts:
        odata = (a.get("@odata.type") or "")
        if "fileAttachment" not in odata:
            continue

        content_bytes = a.get("contentBytes")
        if not content_bytes:
            continue

        content_id = (a.get("contentId") or "").strip().strip("<>").strip()
        is_inline = bool(a.get("isInline"))

        # We only care about inline images (logos/signatures)
        if not is_inline or not content_id:
            continue

        filename = a.get("name") or "inline"
        content_type = a.get("contentType") or "application/octet-stream"

        raw = base64.b64decode(content_bytes)

        saved = TicketAttachment.objects.create(
            comment=comment,
            filename=filename,
            content_type=content_type,
            content_id=content_id,
            is_inline=True,
        )
        saved.file.save(filename, ContentFile(raw), save=True)

        cid_to_url[content_id] = saved.file.url

    if not cid_to_url:
        return

    html = comment.body_html
    for cid, url in cid_to_url.items():
        html = re.sub(
            rf'src=["\']cid:{re.escape(cid)}["\']',
            f'src="{url}"',
            html,
            flags=re.IGNORECASE
        )

    comment.body_html = html
    comment.save(update_fields=["body_html"])

def extract_emails(recip_list) -> list[str]:
    out = []
    for r in recip_list or []:
        addr = ((r.get("emailAddress") or {}).get("address") or "").strip()
        if addr and "@" in addr:
            out.append(addr)

    # dedupe (case-insensitive) preserving order
    seen = set()
    uniq = []
    for e in out:
        el = e.lower()
        if el not in seen:
            seen.add(el)
            uniq.append(e)
    return uniq

def upsert_contact(*, email: str, name: str | None, received_at):
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return

    name = (name or "").strip()

    c, created = Contact.objects.get_or_create(
        email=email,
        defaults={
            "name": name,
            "last_seen": received_at,
            "tickets_count": 1,
        },
    )

    if not created:
        update_fields = []
        if name and name != c.name:
            c.name = name
            update_fields.append("name")

        c.last_seen = received_at
        update_fields.append("last_seen")

        c.tickets_count = (c.tickets_count or 0) + 1
        update_fields.append("tickets_count")

        c.save(update_fields=update_fields)

AUTO_SUBJECT_HINTS = [
    "automatic reply",
    "auto reply",
    "autoreply",
    "out of office",
    "ooo:",
    "undeliverable",
    "delivery status notification",
    "delivery failure",
    "mail delivery failed",
    "returned mail",
    "failure notice",
]

BOUNCE_SENDER_HINTS = [
    "postmaster@",
    "mailer-daemon@",
]

def mailbox_is_in_recipients(mailbox: str, to_emails: list[str], cc_emails: list[str]) -> bool:
    mb = (mailbox or "").strip().lower()
    allr = [e.lower() for e in (to_emails or []) + (cc_emails or [])]
    return mb in allr

def is_auto_reply_or_bounce(*, subject: str, from_email: str, body_text: str = "") -> bool:
    s = (subject or "").strip().lower()
    f = (from_email or "").strip().lower()
    b = (body_text or "").strip().lower()

    # tipični bounce senderi
    if any(h in f for h in BOUNCE_SENDER_HINTS):
        return True

    # tipični subject patterni
    if any(h in s for h in AUTO_SUBJECT_HINTS):
        return True

    # tipični sadržaj bounce-a
    if "delivery has failed" in b or "delivery status notification" in b or "undeliverable" in b:
        return True

    return False

class Command(BaseCommand):
    help = "Ingest new emails from the support mailbox and create tickets."

    def handle(self, *args, **options):
        mailbox = settings.M365_MAILBOX
        if not mailbox:
            return

        # system user
        User = get_user_model()
        system_username = getattr(settings, "EMAIL_INGEST_SYSTEM_USERNAME", "system")
        system_user, _ = User.objects.get_or_create(username=system_username, defaults={"is_staff": True})

        # cursor/state
        state, _ = IngestState.objects.get_or_create(name="m365_inbox")

        since_iso = None
        if state.last_received_at:
            # overlap 10 min to avoid missing delayed messages; dedupe will prevent duplicates
            overlap_start = state.last_received_at - timedelta(minutes=10)
            since_iso = overlap_start.astimezone(dt_timezone.utc).isoformat().replace("+00:00", "Z")

        messages = list_inbox_messages(mailbox=mailbox, since_iso=since_iso, top=50)

        newest_dt = state.last_received_at

        created = 0
        skipped = 0

        for m in messages:
            msg_id = m.get("id") or ""
            conv_id = m.get("conversationId") or ""
            internet_msg_id = (m.get("internetMessageId") or "").strip()
            subject = (m.get("subject") or "").strip() or "(No subject)"
            body_obj = m.get("body") or {}
            body_type = (body_obj.get("contentType") or "text").lower()
            raw_body = (body_obj.get("content") or "").strip()

            html_body = ""
            text_body = ""

            if body_type == "html":
                html_body = sanitize_html(raw_body)
                text_body = html_to_text(raw_body)
            else:
                text_body = raw_body
                html_body = ""

            frm = (m.get("from") or {}).get("emailAddress") or {}
            customer_name = (frm.get("name") or "").strip()
            customer_email = (frm.get("address") or "").strip()

            to_emails = extract_emails(m.get("toRecipients"))
            cc_emails = extract_emails(m.get("ccRecipients"))

            received_str = m.get("receivedDateTime")

            received_dt = parse_datetime(received_str) if received_str else None

            if received_dt and timezone.is_naive(received_dt):
                received_dt = timezone.make_aware(received_dt, dt_timezone.utc)

            # --- AUTO-REPLY / BOUNCE FILTER (NE OTVARAJ TICKET) ---
            if is_auto_reply_or_bounce(subject=subject, from_email=customer_email, body_text=text_body):
                skipped += 1
                if received_dt and (newest_dt is None or received_dt > newest_dt):
                    newest_dt = received_dt
                continue

            # --- (OPCIONALNO, ali preporučeno) mora biti poslano na support mailbox ---
            # ako želiš da *samo* mailovi gdje je support u To/Cc otvaraju ticket
            if not mailbox_is_in_recipients(settings.M365_MAILBOX, to_emails, cc_emails):
                skipped += 1
                if received_dt and (newest_dt is None or received_dt > newest_dt):
                    newest_dt = received_dt
                continue

            # Avoid duplicates: if we've already created a ticket for this external message id
            # Use Graph "id" as the primary unique key, store it in external_message_id.
            if msg_id and TicketComment.objects.filter(external_message_id=msg_id).exists():
                skipped += 1
                # still advance cursor
                if received_dt and (newest_dt is None or received_dt > newest_dt):
                    newest_dt = received_dt
                continue

            upsert_contact(
                email=customer_email,
                name=customer_name,
                received_at=received_dt or timezone.now()
            )

            # Threading: same conversationId => same ticket
            existing = None
            if conv_id:
                existing = Ticket.objects.filter(external_conversation_id=conv_id).order_by("-id").first()

            if existing:
                # Add as new message in existing ticket
                c = TicketComment.objects.create(
                    ticket=existing,
                    author=system_user,
                    is_internal=False,
                    external_message_id=msg_id,
                    direction="in",
                    sender_name=customer_name,
                    sender_email=customer_email,
                    received_at=received_dt,
                    body_text=text_body,
                    body_html=html_body,
                )

                attach_inline_images_and_rewrite_cids(mailbox=mailbox, msg_id=msg_id, comment=c)

                # update ticket timestamps / customer fields if needed
                if customer_email and not existing.customer_email:
                    existing.customer_email = customer_email
                    existing.customer_name = customer_name
                if received_dt:
                    existing.received_at = existing.received_at or received_dt
                if to_emails and not (existing.original_to or "").strip():
                    existing.original_to = "; ".join(to_emails)

                if cc_emails and not (existing.original_cc or "").strip():
                    existing.original_cc = "; ".join(cc_emails)
                existing.updated_at = timezone.now()
                existing.save()

                created += 1  # (count as ingested message)
            else:
                # Create new ticket for this conversation
                t = Ticket.objects.create(
                    title=subject[:200],
                    description="",  # no duplication
                    created_by=system_user,
                    assigned_to=None,
                    status=Ticket.Status.NEW,
                    priority=Ticket.Priority.NORMAL,
                    source="email",
                    customer_email=customer_email,
                    customer_name=customer_name,
                    original_to="; ".join(to_emails),
                    original_cc="; ".join(cc_emails),
                    external_message_id=msg_id,
                    external_conversation_id=conv_id or internet_msg_id,
                    received_at=received_dt,
                )
                c = TicketComment.objects.create(
                    ticket=t,
                    author=system_user,
                    is_internal=False,
                    external_message_id=msg_id,
                    direction="in",
                    sender_name=customer_name,
                    sender_email=customer_email,
                    received_at=received_dt,
                    body_text=text_body,
                    body_html=html_body,
                )

                attach_inline_images_and_rewrite_cids(mailbox=mailbox, msg_id=msg_id, comment=c)

                created += 1

            if received_dt and (newest_dt is None or received_dt > newest_dt):
                newest_dt = received_dt

        # Update cursor
        if newest_dt:
            state.last_received_at = newest_dt
            state.save(update_fields=["last_received_at"])

