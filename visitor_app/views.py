from django.shortcuts import render, redirect, get_object_or_404, reverse
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import HttpResponse, JsonResponse, HttpResponseBadRequest
from django.utils import timezone
from django.core.paginator import Paginator
from django.db.models import Q
from core.models import (
    Event,
    Ticket,
    SupportTicket,
    Order,
    OrderTicket,
    EventPackage,
    UserPackageSubscription,
)
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth import update_session_auth_hash
from visitor_app.models import Favorite
from core.utils import annotate_unread_counts, mark_ticket_messages_read
import logging
from django.views.decorators.http import require_http_methods
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.clickjacking import xframe_options_exempt
import json
import base64
import qrcode
import io
from decimal import Decimal

logger = logging.getLogger(__name__)


def _order_ticket_unit_price(order):
    if not order.quantity:
        return Decimal("0.00")
    return (order.total_price / order.quantity).quantize(Decimal("0.01"))


@login_required
def visitor_dashboard(request):
    # Проверяем тип пользователя
    if request.user.user_type != "visitor":
        # Если зашел партнер, перенаправляем его на его кабинет
        return redirect("partner:dashboard")

    now = timezone.now()

    active_orders = (
        Order.objects.filter(participant_data__contains={"email": request.user.email})
        .exclude(payment_status="canceled")
        .exclude(payment_status="refunded")
        .filter(
            ticket__event__date_time__gte=now,
            attended=False,
        )
        .filter(
            Q(tickets__isnull=True)
            | Q(tickets__is_refunded=False, tickets__attended=False)
        )
        .select_related("ticket", "ticket__event")
        .prefetch_related("tickets")
        .order_by("-created_at")
        .distinct()
    )
    orders_page = Paginator(active_orders, 12).get_page(request.GET.get("page", 1))
    orders_page_range = orders_page.paginator.get_elided_page_range(
        orders_page.number,
        on_each_side=1,
        on_ends=1,
    )

    # Распределяем билеты отдельно: посещённый билет сразу попадает в историю,
    # а остальные билеты того же заказа остаются активными.
    ticket_items = []

    for order in orders_page:
        event = order.ticket.event
        tickets = list(order.tickets.all())
        purchase_price = _order_ticket_unit_price(order)

        if tickets:
            for ot in tickets:
                if ot.is_refunded or ot.attended:
                    continue
                item = {
                    "order": order,
                    "order_ticket": ot,
                    "event": event,
                    "ticket": order.ticket,
                    "participant_data": order.participant_data,
                    "price": purchase_price,
                }
                ticket_items.append(item)
        else:
            for _ in range(order.quantity):
                ticket_items.append({
                    "order": order,
                    "order_ticket": None,
                    "event": event,
                    "ticket": order.ticket,
                    "participant_data": order.participant_data,
                    "price": purchase_price,
                })

    # Получаем активную подписку пользователя
    user_subscription = (
        UserPackageSubscription.objects.filter(user=request.user, is_active=True)
        .select_related("package")
        .first()
    )


    context = {
        "user": request.user,
        "user_orders": orders_page,
        "ticket_items": ticket_items,
        "orders_page": orders_page,
        "orders_page_range": orders_page_range,
        "now": now,
        "user_subscription": user_subscription,
        "has_active_subscription": user_subscription is not None,
    }
    return render(request, "visitor/dashboard.html", context)

@login_required
def visitor_order_history(request):
    if request.user.user_type != "visitor":
        return redirect("visitor:dashboard")

    now = timezone.now()

    history_orders = (
        Order.objects.filter(participant_data__contains={"email": request.user.email})
        .exclude(payment_status="canceled")
        .filter(
            Q(ticket__event__date_time__lt=now)
            | Q(payment_status="refunded")
            | Q(tickets__is_refunded=True)
            | Q(tickets__attended=True)
        )
        .select_related("ticket", "ticket__event")
        .prefetch_related("tickets")
        .order_by("-created_at")
        .distinct()
    )
    orders_page = Paginator(history_orders, 12).get_page(request.GET.get("page", 1))
    orders_page_range = orders_page.paginator.get_elided_page_range(
        orders_page.number,
        on_each_side=1,
        on_ends=1,
    )

    past_ticket_items = []
    for order in orders_page:
        event = order.ticket.event
        tickets = list(order.tickets.all())
        purchase_price = _order_ticket_unit_price(order)
        if tickets:
            for order_ticket in tickets:
                if (
                    event.date_time >= now
                    and order.payment_status != "refunded"
                    and not order_ticket.is_refunded
                    and not order_ticket.attended
                ):
                    continue
                past_ticket_items.append({
                    "order": order,
                    "order_ticket": order_ticket,
                    "event": event,
                    "ticket": order.ticket,
                    "participant_data": order.participant_data,
                    "price": purchase_price,
                })
        else:
            for _ in range(order.quantity):
                past_ticket_items.append({
                    "order": order,
                    "order_ticket": None,
                    "event": event,
                    "ticket": order.ticket,
                    "participant_data": order.participant_data,
                    "price": purchase_price,
                })

    context = {
        "user": request.user,
        "past_ticket_items": past_ticket_items,
        "orders_page": orders_page,
        "orders_page_range": orders_page_range,
    }
    return render(request, "visitor/order_history.html", context)

@login_required
def settings(request):
    """Страница настроек профиля: отображение данных и смена пароля."""
    
    # Инициализация формы смены пароля
    password_form = None
    
    if request.method == "POST":
        # Проверяем, что запрос именно на смену пароля (можно добавить скрытое поле или проверку префикса имени кнопки)
        if 'change_password' in request.POST:
            password_form = PasswordChangeForm(user=request.user, data=request.POST)
            if password_form.is_valid():
                password_form.save()
                update_session_auth_hash(request, password_form.user)
                messages.success(request, "Пароль успешно изменён!")
                return redirect("visitor:settings") # Перезагружаем страницу, чтобы очистить форму
            # Если форма не валидна, мы продолжим рендерить страницу с ошибками
        elif 'save_consent' in request.POST:
            # Обновление согласия на рассылку (можно отказаться в любой момент)
            new_consent = 'consent_marketing' in request.POST
            if request.user.set_marketing_consent(new_consent):
                if new_consent:
                    messages.success(request, "Согласие на рассылку сохранено.")
                else:
                    messages.error(request, "Вы отказались от рассылок.")
            return redirect("visitor:settings")
        else:
            # Здесь можно обработать обновление имени/телефона, если добавите такие формы
            pass
    else:
        password_form = PasswordChangeForm(user=request.user)

    # Получаем данные пользователя для отображения в карточке
    user_data = {
        'name': request.user.get_full_name() or request.user.username,
        'email': request.user.email,
        'phone': getattr(request.user, 'phone', 'Не указан') or 'Не указан'
    }

    return render(request, "visitor/settings.html", {
        "form": password_form,
        "user_data": user_data,
        "errors": password_form.errors if password_form else {}
    })

@login_required
@require_http_methods(["POST"])
def save_field(request):
    """Сохранение отдельного поля профиля пользователя через AJAX."""
    field_name = request.POST.get("field_name")
    field_value = request.POST.get("field_value")

    if not field_name:
        return JsonResponse({"status": "error", "message": "Не указано поле"}, status=400)

    # Разрешённые поля для редактирования
    allowed_fields = ["name", "phone"]

    if field_name not in allowed_fields:
        return JsonResponse({"status": "error", "message": "Недопустимое поле"}, status=400)

    try:
        if field_name == "name":
            parts = field_value.strip().split()
            if len(parts) >= 2:
                request.user.first_name = parts[0]
                request.user.last_name = parts[-1]
            elif len(parts) == 1:
                request.user.first_name = parts[0]
            request.user.save(update_fields=["first_name", "last_name"])
        elif field_name == "phone":
            phone_clean = field_value.strip()
            if phone_clean:
                # Допускаем только цифры, +, -, скобки, пробелы
                if not all(c.isdigit() or c in '+-() ' for c in phone_clean):
                    return JsonResponse({"status": "error", "message": "Номер телефона может содержать только цифры, +, -, скобки и пробелы"}, status=400)
                # Минимум 10 цифр
                digits = ''.join(c for c in phone_clean if c.isdigit())
                if len(digits) < 10:
                    return JsonResponse({"status": "error", "message": "Номер телефона должен содержать минимум 10 цифр"}, status=400)
            request.user.phone = phone_clean if phone_clean else None
            request.user.save(update_fields=["phone"])
        return JsonResponse({"status": "success"})
    except Exception as e:
        logger.error("Ошибка сохранения поля %s: %s", field_name, e, exc_info=True)
        return JsonResponse({"status": "error", "message": str(e)}, status=500)


def buy_ticket(request, ticket_id=None):
    """
    Страница покупки билета.
    """
    ticket = get_object_or_404(Ticket, id=ticket_id)

    # Если пользователь авторизован, заполняем форму его данными
    initial_data = {}
    if request.user.is_authenticated:
        initial_data = {
            'name': request.user.get_full_name() or request.user.username,
            'email': request.user.email,
            'phone': getattr(request.user, 'phone', '')
        }

    context = {
        'ticket': ticket,
        'initial_data': initial_data
    }

    return render(request, 'payment/buy_ticket.html', context)

@login_required
def visitor_chats(request):
    """
    Страница конкретного чата ДЛЯ УЧАСТНИКА.
    Показывает переписку по конкретному билету типа 'participant'.
    """
    selected_ticket = None
    chat_messages = []

    # Фильтруем ТОЛЬКО свои билеты (где я - автор вопроса)
    tickets = SupportTicket.objects.filter(
        user=request.user,
        ticket_type='participant'
    ).order_by("-created_at")

    if request.GET.get("ticket_id"):
        try:
            ticket_id = int(request.GET.get("ticket_id"))
            # Ищем билет, принадлежащий именно этому пользователю
            selected_ticket = get_object_or_404(
                SupportTicket,
                id=ticket_id,
                user=request.user,
                ticket_type='participant'
            )
            # Загружаем сообщения сразу одним запросом
            chat_messages = selected_ticket.messages.all().order_by('created_at')
            mark_ticket_messages_read(selected_ticket, request.user)
        except (ValueError, TypeError):
            pass # Некорректный ID или тип данных

    context = {
        "tickets": tickets,
        "selected_ticket": selected_ticket,
        "chat_messages": chat_messages,
    }
    return render(request, "visitor/chats.html", context)


@login_required
def visitor_chats_list(request):
    """
    Страница списка чатов ДЛЯ УЧАСТНИКА.
    Показывает тикеты типа 'participant', которые создал текущий пользователь.
    """
    tickets = SupportTicket.objects.filter(
        user=request.user,
        ticket_type='participant'
    ).order_by("-created_at").select_related('event') # Оптимизация запроса к событию

    # Добавляем последнее сообщение каждому билету "на лету"
    for ticket in tickets:
        # Используем order_by + first() — самый эффективный способ получить один объект
        last_message = ticket.messages.all().order_by('created_at').first()
        setattr(ticket, 'last_message', last_message)

    selected_ticket = None
    
    # Обработка открытия конкретного чата (?ticket_id=...)
    if request.GET.get("ticket_id"):
        try:
            ticket_id = int(request.GET.get("ticket_id"))
            # Проверяем, принадлежит ли этот билет текущему пользователю
            selected_ticket = get_object_or_404(SupportTicket, id=ticket_id, user=request.user)
        except (ValueError, TypeError):
            pass # Если передан некорректный ID, просто игнорируем его

    context = {
        "tickets": tickets,
        "selected_ticket": selected_ticket,
    }
    return render(request, "visitor/chats_list.html", context)

@login_required
@require_http_methods(["GET"])
@xframe_options_exempt
def display_ticket(request, order_id):
    order = get_object_or_404(
        Order.objects.select_related("ticket__event__organizer"),
        id=order_id,
        participant_data__email=request.user.email,
    )
    
    if order.payment_status == "refunded" or not order.is_paid:
        messages.error(request, "Просмотр недоступен.")
        return redirect("visitor:dashboard")

    event = order.ticket.event
    participant = order.participant_data or {}
    place = (event.place_data or {}).get("address", "Место уточняется")
    organizer = event.organizer.get_full_name() or event.organizer.username

    # --- ГЕНЕРАЦИЯ ДАННЫХ QR-КОДОВ ---
    base_url = request.build_absolute_uri('/')[:-1]
    ticket_number_start = getattr(order, 'ticket_number_start', None)
    
    qr_codes = []
    check_link = f"{base_url}{reverse('check_ticket', args=[order.id])}"
    
    for i in range(order.quantity):
        current_ticket_num = i + 1
        qr_text_data = f"{check_link}?ticket_number={current_ticket_num}"
        
        data_payload = {
            "order_id": order.id,
            "ticket_number": current_ticket_num,
            "event_id": event.id,
            "email": participant.get("email") or "",
        }
        
        qr_img_obj = qrcode.make(json.dumps(data_payload, ensure_ascii=False))
        buffer = io.BytesIO()
        qr_img_obj.save(buffer, format="PNG")
        qr_base64 = base64.b64encode(buffer.getvalue()).decode('utf-8')

        qr_codes.append({
            "qr_base64": qr_base64,
            "qr_text": qr_text_data,
            "ticket_number": current_ticket_num,
        })

    context = {
        "order": order,
        "event": event,
        "ticket": order.ticket,
        "participant_name": participant.get("name") or "Участник",
        "email": participant.get("email") or "",
        "price": order.total_price,
        "place": place,
        "organizer": organizer,
        "qr_codes": qr_codes,
        "check_link": check_link,
    }

    html = render(request, "visitor/ticket_display.html", context).content.decode("utf-8")
    import re
    body_match = re.search(r'<body[^>]*>(.*?)</body>', html, re.DOTALL | re.IGNORECASE)
    body_html = body_match.group(1) if body_match else html
    return HttpResponse(body_html, content_type="text/html")

@login_required
@require_http_methods(["GET"])
def ticket_qr(request, order_id):
    """Возвращает PNG QR-код конкретного билета заказа."""
    order = get_object_or_404(
        Order.objects.select_related("ticket__event"),
        id=order_id,
        participant_data__email=request.user.email,
    )

    if order.payment_status == "refunded" or not order.is_paid:
        return HttpResponse(status=403)

    from django.urls import reverse
    ticket_number = int(request.GET.get("ticket_number", 1))
    if ticket_number < 1 or ticket_number > order.quantity:
        return HttpResponse(status=404)

    check_url = f"{request.scheme}://{request.get_host()}{reverse('check_ticket', args=[order.id])}?ticket_number={ticket_number}"

    qr = qrcode.QRCode(version=None, box_size=10, border=2)
    qr.add_data(check_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#00056e", back_color="#ffffff").convert("RGB")
    qr_img = qr_img.resize((200, 200))

    buffer = io.BytesIO()
    qr_img.save(buffer, format="PNG")

    response = HttpResponse(buffer.getvalue(), content_type="image/png")
    response["Content-Disposition"] = f'inline; filename="qr_{order.id}.png"'
    return response


@require_http_methods(["POST"])
@login_required
def toggle_favorite(request, event_id):
    """Добавить/удалить мероприятие из избранного."""
    user = request.user
    
    # Проверяем тип пользователя
    if user.user_type == "partner":
        return JsonResponse({
            'status': 'error',
            'message': 'Для партнёров эта функция недоступна'
        }, status=403)
    
    if user.user_type != "visitor":
        return JsonResponse({
            'status': 'error',
            'message': 'Необходимо войти в аккаунт'
        }, status=403)
    
    event = get_object_or_404(Event, id=event_id)
    
    # Проверяем, есть ли уже в избранном
    favorite, created = Favorite.objects.get_or_create(user=user, event=event)
    
    if not created:
        # Уже есть — удаляем
        favorite.delete()
        return JsonResponse({
            'status': 'removed',
            'message': 'Удалено из избранного'
        })
    
    return JsonResponse({
        'status': 'added',
        'message': 'Добавлено в избранное'
    })


@login_required
def favorites(request):
    """Страница избранных мероприятий."""
    if request.user.user_type != "visitor":
        return redirect('visitor:dashboard')
    
    favorites = Favorite.objects.filter(user=request.user).select_related('event').order_by('-created_at')
    events = [f.event for f in favorites]
    
    return render(request, 'visitor/favorites.html', {
        'favorites': favorites,
        'events': events,
    })
