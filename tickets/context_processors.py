# tickets/context_processors.py
from .models import Ticket
from django.conf import settings

def sidebar_context(request):
    # defaulti
    bucket = (request.GET.get("bucket") or "all").strip()

    if not request.user.is_authenticated:
        return {"bucket": bucket, "sidebar_counts": {}, "open_count": 0}

    qs = Ticket.objects.all()

    open_count = qs.exclude(status__in=[Ticket.Status.RESOLVED, Ticket.Status.CLOSED]).count()

    sidebar_counts = {
        "all": qs.count(),
        "open": open_count,
        "waiting": qs.filter(status=Ticket.Status.WAITING_CUSTOMER).count(),
        "mine": qs.filter(assigned_to=request.user).count(),
        "closed": qs.filter(status__in=[Ticket.Status.RESOLVED, Ticket.Status.CLOSED]).count(),
    }

    return {
        "bucket": bucket,
        "sidebar_counts": sidebar_counts,
        "open_count": open_count,

        "audatex_cae_url": getattr(settings, "AUDATEX_CAE_URL", ""),
        "audatex_ct_url": getattr(settings, "AUDATEX_CT_URL", ""),
        "audatex_int1_url": getattr(settings, "AUDATEX_INT1_URL", ""),
        "audatex_prod_url": getattr(settings, "AUDATEX_PROD_URL", ""),
    }
