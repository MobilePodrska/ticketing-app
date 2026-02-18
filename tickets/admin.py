from django.contrib import admin
from .models import Ticket, TicketComment
from .models import IngestState

class TicketCommentInline(admin.TabularInline):
    model = TicketComment
    extra = 1
    fields = ("author", "is_internal", "body", "created_at")
    readonly_fields = ("created_at",)


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = ("id", "title", "source", "customer_email", "status", "priority", "assigned_to", "created_by", "updated_at")
    list_filter = ("status", "priority", "assigned_to")
    search_fields = ("id", "title", "description")
    ordering = ("-updated_at",)
    inlines = [TicketCommentInline]


@admin.register(TicketComment)
class TicketCommentAdmin(admin.ModelAdmin):
    list_display = ("id", "ticket", "author", "is_internal", "created_at")
    list_filter = ("is_internal", "created_at")
    search_fields = ("ticket__id", "ticket__title", "body")
    ordering = ("-created_at",)

@admin.register(IngestState)
class IngestStateAdmin(admin.ModelAdmin):
    list_display = ("name", "last_received_at")