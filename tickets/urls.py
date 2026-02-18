from django.urls import path
from . import views

app_name = "tickets"

urlpatterns = [
    path("", views.ticket_list, name="list"),
    path("ticket/<int:pk>/", views.ticket_detail, name="detail"),

    # Actions
    path("ticket/<int:pk>/assign-to-me/", views.assign_to_me, name="assign_to_me"),
    path("ticket/<int:pk>/update/", views.ticket_update, name="update"),

    # Reply
    path("ticket/<int:pk>/reply/", views.reply_customer, name="reply_customer"),

    path("cjenici/", views.cjenici, name="cjenici"),

    path("notify/state/", views.notify_state, name="notify_state"),

    path("contacts/", views.contacts_list, name="contacts_list"),

    path("operations/", views.operations_dashboard, name="operations"),
]
