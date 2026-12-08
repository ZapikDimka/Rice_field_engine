from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

SUBMISSIONS_RECEIVED_TOTAL = Counter(
    "competition_submissions_received_total",
    "Кількість нових прийнятих подань після успішного COMMIT",
    labelnames=("ingress_id",),
)

SUBMISSION_RETRIES_TOTAL = Counter(
    "competition_submission_retries_total",
    "Кількість ідемпотентних повторів із наявною квитанцією",
    labelnames=("ingress_id",),
)

RECEIPT_SECONDS = Histogram(
    "competition_receipt_seconds",
    "Час від надходження запиту до видачі квитанції (секунди)",
    labelnames=("ingress_id", "outcome"),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

PENDING_SUBMISSIONS = Gauge(
    "competition_pending_submissions",
    "Поточна довжина черги очікування перевірки",
    labelnames=("event_id",),
)

OLDEST_PENDING_SECONDS = Gauge(
    "competition_oldest_pending_seconds",
    "Вік найдавнішої незавершеної спроби в черзі (секунди)",
    labelnames=("event_id",),
)

TECHNICAL_ERRORS_TOTAL = Counter(
    "competition_technical_errors_total",
    "Технічні помилки та відмови сервісу приймання",
    labelnames=("ingress_id", "reason_code"),
)