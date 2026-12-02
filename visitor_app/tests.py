from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import Event, Order, OrderTicket, Ticket


class VisitorOrderPaginationTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.visitor = user_model.objects.create_user(
            username="pagination-visitor",
            email="pagination-visitor@example.com",
            password="test-password",
            user_type="visitor",
        )
        self.partner = user_model.objects.create_user(
            username="pagination-event-partner",
            email="pagination-event-partner@example.com",
            password="test-password",
            user_type="partner",
        )
        self.client.force_login(self.visitor)

    def _create_order(self, title, date_time):
        event = Event.objects.create(
            organizer=self.partner,
            title=title,
            description="Тестовое мероприятие",
            date_time=date_time,
            status="on_moderation",
        )
        ticket = Ticket.objects.create(
            event=event,
            name="Бесплатный тестовый билет",
            price=0,
            available_quantity=1,
            ticket_description="Тест",
        )
        order = Order.objects.create(
            ticket=ticket,
            participant_data={"email": self.visitor.email},
            total_price=0,
            payment_status="succeeded",
            is_paid=True,
            purchase_type="free_registration",
        )

    def test_dashboard_paginates_active_tickets(self):
        for index in range(13):
            self._create_order(
                f"Предстоящее событие {index}",
                timezone.now() + timedelta(days=index + 1),
            )

        url = reverse("visitor:dashboard")
        first_page = self.client.get(url)
        second_page = self.client.get(url, {"page": 2})

        self.assertEqual(first_page.status_code, 200)
        self.assertEqual(len(first_page.context["ticket_items"]), 12)
        self.assertEqual(first_page.content.count(b'class="card ticket-card"'), 12)
        self.assertContains(first_page, 'class="visitor-pagination-bar"')
        self.assertContains(first_page, "visitor-pagination-link")
        self.assertContains(first_page, "page=2")
        self.assertEqual(second_page.status_code, 200)
        self.assertEqual(second_page.content.count(b'class="card ticket-card"'), 1)

    def test_order_history_paginates_past_tickets(self):
        for index in range(13):
            self._create_order(
                f"Прошедшее событие {index}",
                timezone.now() - timedelta(days=index + 1),
            )

        url = reverse("visitor:order_history")
        first_page = self.client.get(url)
        second_page = self.client.get(url, {"page": 2})

        self.assertEqual(first_page.status_code, 200)
        self.assertEqual(len(first_page.context["past_ticket_items"]), 12)
        self.assertEqual(first_page.content.count(b'class="card ticket-card"'), 12)
        self.assertContains(first_page, 'class="visitor-pagination-bar"')
        self.assertContains(first_page, "visitor-pagination-link")
        self.assertContains(first_page, "page=2")
        self.assertEqual(second_page.status_code, 200)
        self.assertEqual(second_page.content.count(b'class="card ticket-card"'), 1)

    def test_ticket_displays_original_purchase_price_after_admin_price_change(self):
        event = Event.objects.create(
            organizer=self.partner,
            title="Платное мероприятие",
            description="Тестовое мероприятие",
            date_time=timezone.now() + timedelta(days=1),
            status="active",
        )
        ticket = Ticket.objects.create(
            event=event,
            name="Билет",
            price=1,
            available_quantity=0,
        )
        order = Order.objects.create(
            ticket=ticket,
            participant_data={"email": self.visitor.email},
            total_price=Decimal("1.00"),
            quantity=1,
            payment_status="succeeded",
            is_paid=True,
        )
        ticket.price = Decimal("3.00")
        ticket.save(update_fields=["price"])

        dashboard_response = self.client.get(reverse("visitor:dashboard"))

        self.assertEqual(dashboard_response.status_code, 200)
        self.assertEqual(
            dashboard_response.context["ticket_items"][0]["price"],
            Decimal("1.00"),
        )

        display_response = self.client.get(
            reverse("visitor:display_ticket", args=[order.pk])
        )
        self.assertEqual(display_response.status_code, 200)
        self.assertContains(display_response, "Итого: 1 ₽")

    def test_dashboard_hides_refund_button_after_event_refund_deadline(self):
        event = Event.objects.create(
            organizer=self.partner,
            title="Мероприятие с закрытым возвратом",
            description="Тестовое мероприятие",
            date_time=timezone.now() + timedelta(hours=49),
            refund_deadline_hours=48,
            status="active",
        )
        ticket = Ticket.objects.create(
            event=event,
            name="Билет",
            price=10,
            available_quantity=0,
        )
        order = Order.objects.create(
            ticket=ticket,
            participant_data={"email": self.visitor.email},
            total_price=10,
            quantity=1,
            payment_status="succeeded",
            is_paid=True,
        )
        if not order.tickets.exists():
            OrderTicket.objects.create(order=order)
        refund_url = reverse(
            "visitor:refund_ticket",
            args=[order.pk, order.tickets.first().pk],
        )

        response = self.client.get(reverse("visitor:dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, refund_url)

        event.date_time = timezone.now() + timedelta(hours=47)
        event.save(update_fields=["date_time"])
        response = self.client.get(reverse("visitor:dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, refund_url)
