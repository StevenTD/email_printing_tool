import calendar
from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, DateTimeField
from django.db.models.functions import Coalesce, TruncDate, TruncHour
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.access import require_mailprint_admin, require_mailprint_operator
from core.models import AppConfiguration, AuditLog, WorkerHeartbeat, WorkerLog
from mails.models import Acknowledgement, ReceivedEmail
from printing.models import PrintJob, PrintLog


def _dashboard_selection(request):
    period = request.GET.get("period", "daily")
    if period not in ("daily", "monthly"):
        period = "daily"
    today = timezone.localdate()

    if period == "daily":
        date_value = request.GET.get("date")
        if not date_value:
            return period, today
        selected_date = parse_date(date_value)
        if selected_date is None or selected_date.isoformat() != date_value:
            raise ValueError("date must use YYYY-MM-DD format.")
        if selected_date > today:
            raise ValueError("Choose today or an earlier date.")
        return period, selected_date

    month_value = request.GET.get("month")
    if not month_value:
        return period, today.replace(day=1)
    try:
        selected_month = datetime.strptime(month_value, "%Y-%m").date()
    except ValueError as exc:
        raise ValueError("month must use YYYY-MM format.") from exc
    selected_month = selected_month.replace(day=1)
    if selected_month.strftime("%Y-%m") != month_value:
        raise ValueError("month must use YYYY-MM format.")
    if selected_month > today.replace(day=1):
        raise ValueError("Choose this month or an earlier month.")
    return period, selected_month


def _dashboard_period_url(view_name, period, selected_date):
    query = {"period": period}
    if period == "daily":
        query["date"] = selected_date.isoformat()
    else:
        query["month"] = selected_date.strftime("%Y-%m")
    return f"{reverse(view_name)}?{urlencode(query)}"


def _shift_month(value, offset):
    month_index = value.year * 12 + value.month - 1 + offset
    year, month = divmod(month_index, 12)
    return value.replace(year=year, month=month + 1)


def _bucket_counts(queryset, timestamp_field, truncation, current_timezone):
    return {
        row["bucket"]: row["count"]
        for row in queryset.annotate(
            bucket=truncation(timestamp_field, tzinfo=current_timezone)
        )
        .values("bucket")
        .annotate(count=Count("pk"))
    }


def _dashboard_chart_data(period, period_start, period_end):
    current_timezone = timezone.get_current_timezone()
    if period == "daily":
        bucket_count = 24
        truncation = TruncHour
        chart_data = [
            {
                "label": f"{hour:02d}:00",
                "received_count": 0,
                "acknowledged_count": 0,
                "edats_acknowledged_count": 0,
            }
            for hour in range(bucket_count)
        ]
    else:
        bucket_count = calendar.monthrange(
            period_start.year,
            period_start.month,
        )[1]
        truncation = TruncDate
        chart_data = [
            {
                "label": f"{day:02d}",
                "received_count": 0,
                "acknowledged_count": 0,
                "edats_acknowledged_count": 0,
            }
            for day in range(1, bucket_count + 1)
        ]

    received_emails = ReceivedEmail.objects.annotate(
        statistics_timestamp=Coalesce(
            "date_received",
            "fetched_at",
            output_field=DateTimeField(),
        )
    ).filter(
        statistics_timestamp__gte=period_start,
        statistics_timestamp__lt=period_end,
    )
    acknowledged_emails = ReceivedEmail.objects.filter(
        acknowledged=True,
        acknowledged_at__gte=period_start,
        acknowledged_at__lt=period_end,
    )
    edats_acknowledgements = Acknowledgement.objects.filter(
        is_edats=True,
        status=Acknowledgement.Status.SENT,
        sent_at__gte=period_start,
        sent_at__lt=period_end,
    )

    for metric, queryset, timestamp_field in (
        ("received_count", received_emails, "statistics_timestamp"),
        ("acknowledged_count", acknowledged_emails, "acknowledged_at"),
        ("edats_acknowledged_count", edats_acknowledgements, "sent_at"),
    ):
        for bucket, count in _bucket_counts(
            queryset,
            timestamp_field,
            truncation,
            current_timezone,
        ).items():
            index = bucket.hour if period == "daily" else bucket.day - 1
            chart_data[index][metric] += count

    max_count = max(
        (
            point[metric]
            for point in chart_data
            for metric in (
                "received_count",
                "acknowledged_count",
                "edats_acknowledged_count",
            )
        ),
        default=0,
    )
    for point in chart_data:
        for metric in (
            "received_count",
            "acknowledged_count",
            "edats_acknowledged_count",
        ):
            point[f"{metric}_height"] = (
                round(point[metric] / max_count * 100, 1)
                if max_count
                else 0
            )
    return chart_data, max_count


def _dashboard_stats(period="daily", selected_date=None):
    if period not in ("daily", "monthly"):
        period = "daily"
    today = timezone.localdate()
    selected_date = selected_date or today
    if period == "monthly":
        start_date = selected_date.replace(day=1)
        if start_date.month == 12:
            end_date = start_date.replace(year=start_date.year + 1, month=1)
        else:
            end_date = start_date.replace(month=start_date.month + 1)
        period_label = start_date.strftime("%B %Y")
    else:
        start_date = selected_date
        end_date = selected_date + timedelta(days=1)
        period_label = start_date.isoformat()
    period_start = timezone.make_aware(datetime.combine(start_date, time.min))
    period_end = timezone.make_aware(datetime.combine(end_date, time.min))
    chart_data, chart_max_count = _dashboard_chart_data(
        period,
        period_start,
        period_end,
    )
    statistics_totals = {
        metric: sum(point[metric] for point in chart_data)
        for metric in (
            "received_count",
            "acknowledged_count",
            "edats_acknowledged_count",
        )
    }
    previous_date = (
        _shift_month(start_date, -1)
        if period == "monthly"
        else start_date - timedelta(days=1)
    )
    next_date = (
        _shift_month(start_date, 1)
        if period == "monthly"
        else start_date + timedelta(days=1)
    )
    current_period_date = (
        today.replace(day=1)
        if period == "monthly"
        else today
    )
    configuration = AppConfiguration.objects.order_by("key").first()
    worker = WorkerHeartbeat.objects.order_by("key").first()
    return {
        "stats_period": period,
        "period_label": period_label,
        "selected_date_input": start_date.isoformat(),
        "selected_month_input": start_date.strftime("%Y-%m"),
        "today_input": today.isoformat(),
        "current_month_input": today.strftime("%Y-%m"),
        "daily_period_url": _dashboard_period_url(
            "core:dashboard",
            "daily",
            start_date,
        ),
        "monthly_period_url": _dashboard_period_url(
            "core:dashboard",
            "monthly",
            start_date,
        ),
        "previous_period_url": _dashboard_period_url(
            "core:dashboard",
            period,
            previous_date,
        ),
        "next_period_url": (
            _dashboard_period_url("core:dashboard", period, next_date)
            if next_date <= current_period_date
            else ""
        ),
        "chart_title": (
            f"Hourly activity on {start_date.isoformat()}"
            if period == "daily"
            else f"Daily activity in {period_label}"
        ),
        "chart_data": chart_data,
        "chart_has_data": chart_max_count > 0,
        **statistics_totals,
        "new_count": ReceivedEmail.objects.filter(status=ReceivedEmail.Status.NEW).count(),
        "held_count": ReceivedEmail.objects.filter(status=ReceivedEmail.Status.HELD).count(),
        "printed_today_count": (
            PrintLog.objects.filter(
                result=PrintLog.Result.SUCCESS,
                printed_at__date=today,
            )
            .values("email_id")
            .distinct()
            .count()
        ),
        "failed_count": ReceivedEmail.objects.filter(status=ReceivedEmail.Status.FAILED).count(),
        "last_fetch_at": worker.last_fetch_at if worker else None,
        "worker_running": worker.running if worker else False,
        "auto_print_enabled": configuration.auto_print_enabled if configuration else False,
    }


@login_required
def dashboard(request):
    require_mailprint_operator(request.user)
    try:
        period, selected_date = _dashboard_selection(request)
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    context = _dashboard_stats(period, selected_date)
    context["dashboard_stats_url"] = _dashboard_period_url(
        "core:dashboard_stats",
        period,
        selected_date,
    )
    context["recent_activity"] = WorkerLog.objects.select_related("email")[:10]
    return render(request, "core/dashboard.html", context)


@login_required
def dashboard_stats(request):
    require_mailprint_operator(request.user)
    try:
        period, selected_date = _dashboard_selection(request)
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    return render(
        request,
        "core/_dashboard_stats.html",
        _dashboard_stats(period, selected_date),
    )


@login_required
@require_POST
def toggle_auto_print(request):
    require_mailprint_admin(request.user)
    requested_state = request.POST.get("enabled")
    if requested_state not in ("true", "false"):
        return HttpResponseBadRequest("enabled must be true or false")

    configuration, _ = AppConfiguration.objects.get_or_create(key=1)
    configuration.auto_print_enabled = requested_state == "true"
    configuration.save(update_fields=["auto_print_enabled", "updated_at"])
    if not configuration.auto_print_enabled:
        now = timezone.now()
        pending_jobs = PrintJob.objects.filter(
            automatic=True,
            status=PrintJob.Status.QUEUED,
        )
        affected_email_ids = list(pending_jobs.values_list("email_id", flat=True))
        pending_jobs.update(
            status=PrintJob.Status.CANCELLED,
            completed_at=now,
        )
        ReceivedEmail.objects.filter(
            pk__in=affected_email_ids,
            status=ReceivedEmail.Status.QUEUED,
        ).update(status=ReceivedEmail.Status.HELD)
    AuditLog.objects.create(
        user=request.user,
        action="auto_print_enabled" if configuration.auto_print_enabled else "auto_print_disabled",
        object_type="AppConfiguration",
        object_id="1",
        details={"enabled": configuration.auto_print_enabled},
    )
    state = "ON" if configuration.auto_print_enabled else "OFF"
    messages.success(request, f"Auto-print is now {state}.")

    next_url = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect(reverse("core:dashboard"))
