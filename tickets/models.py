from django.conf import settings
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver

class Ticket(models.Model):
    class Status(models.TextChoices):
        NEW = "NEW", "New"
        IN_PROGRESS = "IN_PROGRESS", "In progress"
        WAITING_CUSTOMER = "WAITING_CUSTOMER", "Waiting customer"
        RESOLVED = "RESOLVED", "Resolved"
        CLOSED = "CLOSED", "Closed"

    class Priority(models.TextChoices):
        LOW = "LOW", "Low"
        NORMAL = "NORMAL", "Normal"
        HIGH = "HIGH", "High"
        URGENT = "URGENT", "Urgent"

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)

    status = models.CharField(max_length=32, choices=Status.choices, default=Status.NEW)
    priority = models.CharField(max_length=16, choices=Priority.choices, default=Priority.NORMAL)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="tickets_created",
    )
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="tickets_assigned",
        null=True,
        blank=True,
    )

    # Email integration fields (Office 365)
    customer_email = models.EmailField(blank=True, default="")
    customer_name = models.CharField(max_length=200, blank=True, default="")

    # Original recipients (for Reply All)
    original_to = models.TextField(blank=True, default="")
    original_cc = models.TextField(blank=True, default="")

    source = models.CharField(max_length=50, blank=True, default="manual")  # manual / email

    external_message_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    external_conversation_id = models.CharField(max_length=255, blank=True, default="", db_index=True)

    received_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"#{self.id} {self.title}"

class TicketComment(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    body = models.TextField()

    is_internal = models.BooleanField(
        default=True,
        help_text="Internal note (not for customer). For now everything is internal.",
    )

    external_message_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    direction = models.CharField(max_length=10, blank=True, default="in")  # in / out
    sender_name = models.CharField(max_length=200, blank=True, default="")
    sender_email = models.EmailField(blank=True, default="")
    received_at = models.DateTimeField(null=True, blank=True)

    body_text = models.TextField(blank=True, default="")
    body_html = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"Comment #{self.id} on Ticket #{self.ticket_id}"

class IngestState(models.Model):
    """
    Stores ingestion cursor so we only import new emails.
    """
    name = models.CharField(max_length=50, unique=True)
    last_received_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"{self.name}: {self.last_received_at}"

class TicketAttachment(models.Model):
    comment = models.ForeignKey(TicketComment, on_delete=models.CASCADE, related_name="attachments")
    filename = models.CharField(max_length=255, blank=True, default="")
    content_type = models.CharField(max_length=100, blank=True, default="")
    content_id = models.CharField(max_length=255, blank=True, default="", db_index=True)  # CID
    is_inline = models.BooleanField(default=False)
    file = models.FileField(upload_to="ticket_attachments/")

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.filename or f"attachment #{self.id}"

@receiver(post_delete, sender=TicketAttachment)
def delete_attachment_file(sender, instance, **kwargs):
    if instance.file:
        instance.file.delete(save=False)

class TicketAuditLog(models.Model):
    class Action(models.TextChoices):
        UPDATE = "UPDATE", "Update"
        ASSIGN = "ASSIGN", "Assign"
        SYSTEM = "SYSTEM", "System"

    ticket = models.ForeignKey(
        "Ticket",
        on_delete=models.CASCADE,
        related_name="audit_logs",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ticket_audit_logs",
    )

    action = models.CharField(max_length=20, choices=Action.choices, default=Action.UPDATE)

    field = models.CharField(max_length=50)         # npr. "status", "priority", "assigned_to"
    old_value = models.TextField(blank=True, default="")
    new_value = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        who = self.actor.username if self.actor else "system"
        return f"#{self.ticket_id} {self.field}: {self.old_value} -> {self.new_value} ({who})"

class Contact(models.Model):
    email = models.EmailField(unique=True)
    name = models.CharField(max_length=200, blank=True, default="")

    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(null=True, blank=True)

    tickets_count = models.PositiveIntegerField(default=0)

    def __str__(self) -> str:
        return self.email