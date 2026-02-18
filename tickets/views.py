from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods
from django.db import models
from django.db.models import Count
from django.http import HttpResponseBadRequest, JsonResponse, HttpResponse
from django.contrib import messages
from django.core.paginator import Paginator
from django.conf import settings
from django.utils import timezone

from .models import Ticket, TicketComment, TicketAuditLog, Contact
from tickets.integrations.m365_graph import send_mail

import csv
import re

@login_required
def notify_state(request):
    # zadnji ticket po created_at (ili updated_at)
    t = Ticket.objects.order_by("-created_at").values("id", "title", "created_at").first()
    if not t:
        return JsonResponse({"last_id": 0})
    return JsonResponse({
        "last_id": t["id"],
        "title": t["title"],
        "created_at": t["created_at"].isoformat() if t["created_at"] else None,
    })

@login_required
def ticket_list(request):
    qs = Ticket.objects.select_related("assigned_to", "created_by").order_by("-updated_at")

    # Filters (from query string)
    status = (request.GET.get("status") or "").strip()
    priority = (request.GET.get("priority") or "").strip()
    mine = (request.GET.get("mine") or "").strip()
    q = (request.GET.get("q") or "").strip()

    bucket = (request.GET.get("bucket") or "all").strip()

    customer_email = (request.GET.get("customer_email") or "").strip()

    if bucket == "open":
        qs = qs.exclude(status=Ticket.Status.RESOLVED).exclude(status=Ticket.Status.CLOSED)
    elif bucket == "waiting":
        qs = qs.filter(status=Ticket.Status.WAITING_CUSTOMER)
    elif bucket == "mine":
        qs = qs.filter(assigned_to=request.user)
    elif bucket == "closed":
        qs = qs.filter(status__in=[Ticket.Status.RESOLVED, Ticket.Status.CLOSED])

    if status:
        qs = qs.filter(status=status)

    if priority:
        qs = qs.filter(priority=priority)

    if mine == "1":
        qs = qs.filter(assigned_to=request.user)

    if q:
        qs = qs.filter(models.Q(title__icontains=q) | models.Q(description__icontains=q))

    if customer_email:
        qs = qs.filter(customer_email__iexact=customer_email)

    # sačuvaj query parametre bez page
    params = request.GET.copy()
    params.pop("page", None)
    querystring = params.urlencode()

    # paginacija
    paginator = Paginator(qs, 20)
    page_number = request.GET.get("page") or 1
    page_obj = paginator.get_page(page_number)

    ctx = {
        "page_obj": page_obj,
        "status": status,
        "priority": priority,
        "mine": mine,
        "q": q,
        "status_choices": Ticket.Status.choices,
        "priority_choices": Ticket.Priority.choices,
        "querystring": querystring,
        "customer_email": customer_email,
    }
    return render(request, "tickets/ticket_list.html", ctx)

@login_required
def operations_dashboard(request):
    """
    Dashboard v1: backlog + aging + po agentu (bez promjena modela).
    """
    now = timezone.now()

    open_statuses = [Ticket.Status.NEW, Ticket.Status.IN_PROGRESS, Ticket.Status.WAITING_CUSTOMER]

    base_qs = Ticket.objects.filter(status__in=open_statuses)
    open_qs = base_qs.select_related("assigned_to", "created_by").order_by("-updated_at")

    # Backlog totals
    total_open = open_qs.count()
    by_status = open_qs.values("status").annotate(cnt=Count("id")).order_by("status")
    by_priority = open_qs.values("priority").annotate(cnt=Count("id")).order_by("priority")

    # Po agentu (assigned_to)
    # Napomena: assigned_to NULL (ne-dodijeljeno) ćemo prikazati posebno.
    by_agent = (
        open_qs.values("assigned_to__username")
        .annotate(cnt=Count("id"))
        .order_by("-cnt", "assigned_to__username")
    )

    unassigned_count = open_qs.filter(assigned_to__isnull=True).count()

    # Aging buckets (računamo u pythonu na temelju updated_at)
    # (može i created_at/received_at, ali updated_at najčešće najbolje pokazuje "stari backlog")
    buckets = {
        "0-1d": 0,
        "2-3d": 0,
        "4-7d": 0,
        "8-14d": 0,
        "15+d": 0,
    }

    # Za “Top najstarijih”
    # Uzimamo najstarije po updated_at (stagniraju)
    oldest = open_qs.order_by("updated_at")[:20]

    for row in base_qs.values("updated_at"):
        age_days = (now - row["updated_at"]).days
        if age_days <= 1:
            buckets["0-1d"] += 1
        elif age_days <= 3:
            buckets["2-3d"] += 1
        elif age_days <= 7:
            buckets["4-7d"] += 1
        elif age_days <= 14:
            buckets["8-14d"] += 1
        else:
            buckets["15+d"] += 1

    ctx = {
        "total_open": total_open,
        "by_status": list(by_status),
        "by_priority": list(by_priority),
        "by_agent": list(by_agent),
        "unassigned_count": unassigned_count,
        "aging_buckets": buckets,
        "oldest": oldest,
    }
    return render(request, "tickets/operations_dashboard.html", ctx)

@login_required
@require_http_methods(["GET", "POST"])
def ticket_detail(request, pk: int):
    ticket = get_object_or_404(
        Ticket.objects.select_related("assigned_to", "created_by"),
        pk=pk,
    )

    if request.method == "POST":
        body = (request.POST.get("body") or "").strip()
        if body:
            TicketComment.objects.create(
                ticket=ticket,
                author=request.user,
                body=body,
                is_internal=True,
            )
            return redirect("tickets:detail", pk=ticket.pk)

    comments = ticket.comments.select_related("author").order_by("created_at")
    audit_logs = ticket.audit_logs.select_related("actor").all()[:50]

    return render(
        request,
        "tickets/ticket_detail.html",
        {
            "ticket": ticket,
            "comments": comments,
            "audit_logs": audit_logs,  # <-- OVO
            "reply_signature_html": getattr(settings, "REPLY_SIGNATURE_HTML", "") or "",
            "reply_all_cc": ticket.original_cc,
        },
    )

@login_required
@require_http_methods(["POST"])
def assign_to_me(request, pk: int):
    ticket = get_object_or_404(Ticket, pk=pk)

    old = ticket.assigned_to.username if ticket.assigned_to else "-"
    new = request.user.username

    ticket.assigned_to = request.user
    ticket.save(update_fields=["assigned_to", "updated_at"])

    TicketAuditLog.objects.create(
        ticket=ticket,
        actor=request.user,
        action=TicketAuditLog.Action.ASSIGN,
        field="assigned_to",
        old_value=old,
        new_value=new,
    )

    messages.success(request, "Ticket je dodijeljen tebi.")
    return redirect("tickets:detail", pk=ticket.pk)


@login_required
@require_http_methods(["POST"])
def ticket_update(request, pk: int):
    ticket = get_object_or_404(Ticket, pk=pk)

    old_status = ticket.status
    old_priority = ticket.priority

    status = request.POST.get("status")
    priority = request.POST.get("priority")

    allowed_status = {c[0] for c in Ticket.Status.choices}
    allowed_priority = {c[0] for c in Ticket.Priority.choices}

    changed = False

    if status:
        if status not in allowed_status:
            return HttpResponseBadRequest("Invalid status")
        if ticket.status != status:
            ticket.status = status
            changed = True

    if priority:
        if priority not in allowed_priority:
            return HttpResponseBadRequest("Invalid priority")
        if ticket.priority != priority:
            ticket.priority = priority
            changed = True

    if changed:
        ticket.save(update_fields=["status", "priority", "updated_at"])

        if ticket.status != old_status:
            TicketAuditLog.objects.create(
                ticket=ticket,
                actor=request.user,
                action=TicketAuditLog.Action.UPDATE,
                field="status",
                old_value=old_status,
                new_value=ticket.status,
            )

        if ticket.priority != old_priority:
            TicketAuditLog.objects.create(
                ticket=ticket,
                actor=request.user,
                action=TicketAuditLog.Action.UPDATE,
                field="priority",
                old_value=old_priority,
                new_value=ticket.priority,
            )

        messages.success(request, "Ažurirano.")
    else:
        messages.info(request, "Nema promjena.")

    return redirect("tickets:detail", pk=ticket.pk)

@login_required
@require_http_methods(["POST"])
def reply_customer(request, pk: int):
    ticket = get_object_or_404(Ticket, pk=pk)

    old_status = ticket.status

    if not ticket.customer_email:
        messages.error(request, "Ticket nema customer email.")
        return redirect("tickets:detail", pk=ticket.pk)

    html = (request.POST.get("html") or "").strip()

    # 1) makni leading prazne redove
    html = re.sub(r"^(?:\s*<p><br></p>\s*)+", "", html, flags=re.IGNORECASE)

    # 2) više praznih redova -> samo jedan
    html = re.sub(r"(?:<p><br></p>\s*){2,}", "<p><br></p>", html, flags=re.IGNORECASE)

    # 3) prazan paragraf kao &nbsp; -> normalan prazni red
    html = re.sub(r"<p>\s*&nbsp;\s*</p>", "<p><br></p>", html, flags=re.IGNORECASE)

    # 4) Outlook-safe: kontroliraj marginu paragrafa (sprječava ogromne rupe)
    html = re.sub(r"<p(?![^>]*style=)", "<p style=\"margin:0 0 6px 0;\">", html, flags=re.IGNORECASE)

    # - slučaj: cijeli paragraf je samo ">" -> izbaci ga
    html = re.sub(r"<p[^>]*>\s*(?:&gt;|>)\s*</p>", "<p><br></p>", html, flags=re.IGNORECASE)

    # 6) Makni ">" ili "&gt;" NA POČETKU paragrafa (npr. <p>&gt;Poštovani,</p>)
    html = re.sub(r"(<p[^>]*>)\s*(?:&gt;|>)\s*", r"\1", html, flags=re.IGNORECASE)

    # 7) Makni ">" ili "&gt;" koji stoji odmah nakon <br> (npr. <br>&gt;tekst)
    html = re.sub(r"(<br\s*/?>)\s*(?:&gt;|>)\s*", r"\1", html, flags=re.IGNORECASE)

    mode = (request.POST.get("mode") or "reply").strip()
    cc_raw = (request.POST.get("cc") or "").strip()

    if not html or html == "<p><br></p>":
        messages.error(request, "Poruka ne smije biti prazna.")
        return redirect("tickets:detail", pk=ticket.pk)

    # Subject
    subject = ticket.title or ""
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"

    # CC parsing za reply_all (za sada je to prazno dok ne uvedemo stvarni CC iz Graph-a)
    cc_emails = []
    if mode == "reply_all" and cc_raw:
        parts = [p.strip() for p in cc_raw.replace(";", ",").split(",")]
        cc_emails = [p for p in parts if p and "@" in p]
        # makni customer mail ako se slučajno našao u cc
        cc_emails = [e for e in cc_emails if e.lower() != ticket.customer_email.lower()]

    signature_html = getattr(settings, "REPLY_SIGNATURE_HTML", "") or ""

    logo_path = "media/potpis/logo.png"
    logo_cid = "siglogo"

    html_body = f"""
    <div style="font-family: Arial, Helvetica, sans-serif; font-size:14px; color:#222;">
      <div style="line-height:1.35;">
          <div style="margin:0; padding:0;">
            {html}
          </div>
        </div>
      {signature_html}
      <hr style="margin-top:14px; border:none; border-top:1px solid #eee;">
      <small style="color:#777;">Ticket #{ticket.id}</small>
    </div>
    """

    try:
        send_mail(
            mailbox=settings.M365_MAILBOX,
            to_email=ticket.customer_email,
            subject=subject,
            html_body=html_body,
            cc_emails=cc_emails,
            inline_images=[
                {"path": logo_path, "content_id": logo_cid, "name": "logo.png"},
            ],
        )
    except Exception as e:
        messages.error(request, f"Greška pri slanju emaila: {e}")
        return redirect("tickets:detail", pk=ticket.pk)

    TicketComment.objects.create(
        ticket=ticket,
        author=request.user,
        is_internal=False,
        direction="out",
        sender_name=request.user.get_full_name() or request.user.username,
        sender_email=request.user.email or settings.M365_MAILBOX,
        received_at=timezone.now(),
        body_text="",  # jer sad šaljemo HTML
        body_html=html_body,
    )

    # status -> WAITING_CUSTOMER (ako želiš)
    if ticket.status in (Ticket.Status.NEW, Ticket.Status.IN_PROGRESS):
        ticket.status = Ticket.Status.WAITING_CUSTOMER
        ticket.save(update_fields=["status", "updated_at"])

        TicketAuditLog.objects.create(
            ticket=ticket,
            actor=request.user,
            action=TicketAuditLog.Action.SYSTEM,
            field="status",
            old_value=old_status,
            new_value=ticket.status,
        )

    messages.success(request, "Poruka je poslana customeru.")
    return redirect("tickets:detail", pk=ticket.pk)

@login_required
def cjenici(request):
    url = getattr(settings, "PRICE_LISTS_URL", "")
    if not url:
        messages.error(request, "Cjenici link nije konfiguriran.")
        return redirect("tickets:list")
    return redirect(url)

@login_required
def contacts_list(request):
    q = (request.GET.get("q") or "").strip()

    qs = Contact.objects.all().order_by("-last_seen", "-tickets_count", "email")

    if q:
        qs = qs.filter(
            models.Q(email__icontains=q) |
            models.Q(name__icontains=q)
        )

    export = (request.GET.get("export") or "").strip()

    if export == "1":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="address_book.csv"'

        # UTF-8 BOM da Excel lijepo otvori HR slova
        response.write("\ufeff")

        writer = csv.writer(response)
        writer.writerow(["id", "name", "email", "tickets_count", "first_seen", "last_seen"])

        for c in qs:
            writer.writerow([
                c.id,
                c.name,
                c.email,
                c.tickets_count,
                c.first_seen.isoformat() if c.first_seen else "",
                c.last_seen.isoformat() if c.last_seen else "",
            ])

        return response

    paginator = Paginator(qs, 30)
    page_number = request.GET.get("page") or 1
    page_obj = paginator.get_page(page_number)

    # sačuvaj query parametre bez page
    params = request.GET.copy()
    params.pop("page", None)
    querystring = params.urlencode()

    return render(
        request,
        "tickets/contacts_list.html",
        {
            "page_obj": page_obj,
            "q": q,
            "querystring": querystring,
            "bucket": (request.GET.get("bucket") or "all").strip(),  # da sidebar ne poludi
        }
    )
