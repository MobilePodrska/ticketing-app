from django.core.management.base import BaseCommand
from django.conf import settings

from tickets.integrations.m365_graph import graph_get


class Command(BaseCommand):
    help = "Test Microsoft Graph connection by listing last emails from the support mailbox."

    def handle(self, *args, **options):
        mailbox = settings.M365_MAILBOX
        if not mailbox:
            self.stderr.write("M365_MAILBOX is missing. Set it in .env")
            return

        # List latest messages in Inbox
        data = graph_get(
            f"/users/{mailbox}/mailFolders/Inbox/messages",
            params={
                "$top": 5,
                "$select": "id,subject,from,receivedDateTime",
                "$orderby": "receivedDateTime desc",
            },
        )

        items = data.get("value", [])
        self.stdout.write(self.style.SUCCESS(f"OK. Found {len(items)} messages."))

        for m in items:
            subject = m.get("subject", "")
            received = m.get("receivedDateTime", "")
            frm = (m.get("from") or {}).get("emailAddress") or {}
            sender = f'{frm.get("name","")} <{frm.get("address","")}>'
            self.stdout.write(f"- {received} | {sender} | {subject}")
