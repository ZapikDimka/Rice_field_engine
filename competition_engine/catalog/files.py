"""AttachmentService: приватне S3-сховище, квоти та тимчасові посилання (ТЗ §10 «Файли», «Строк посилання»).

Байти не проходять через API при скачуванні: браузер отримує підписане посилання на S3_ENDPOINT_PUBLIC.
"""
import hashlib
import math
import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import BinaryIO, Protocol
from urllib.parse import quote
from uuid import uuid4

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.ports import ProgressPort
from competition_engine.contracts.types import (
    AccessStatus, AttachmentLink, AttachmentStatus, AttachmentView, AuditAction, ReasonCode,
)
from . import store
from .access import access_for, resolve_viewer, solved_for
from .audit import AuditWriter
from .context import current_request_id
from .db import connect

DEFAULT_ATTACHMENT_LINK_TTL_S = 300
DEFAULT_ATTACHMENT_MAX_BYTES = 64 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024
# Решта форматів зберігається як непрозорий application/octet-stream.
SAFE_MEDIA_TYPES = {'text/plain', 'application/zip', 'application/pdf', 'image/png', 'image/jpeg',
                    'application/vnd.tcpdump.pcap', 'application/gzip', 'application/x-tar'}


class QuotaExceeded(Exception):
    pass


class ObjectStore(Protocol):
    def put(self, object_key: str, source: BinaryIO, media_type: str, file_name: str) -> None: ...
    def delete(self, object_key: str) -> None: ...
    def presign_get(self, object_key: str, file_name: str, media_type: str, expires_s: int) -> str: ...


class S3ObjectStore:
    """Запис через внутрішню адресу, підпис посилання — для адреси, яку бачить браузер."""

    def __init__(self):
        import boto3
        from botocore.config import Config

        self.bucket = os.getenv('S3_BUCKET', 'competition-assets')
        options = dict(aws_access_key_id=os.environ['S3_ACCESS_KEY'],
                       aws_secret_access_key=os.environ['S3_SECRET_KEY'], region_name='us-east-1',
                       config=Config(signature_version='s3v4', s3={'addressing_style': 'path'},
                                     retries={'max_attempts': 2}, connect_timeout=2, read_timeout=30))
        self._internal = boto3.client('s3', endpoint_url=os.environ['S3_ENDPOINT_INTERNAL'], **options)
        self._public = boto3.client('s3', endpoint_url=os.getenv('S3_ENDPOINT_PUBLIC',
                                                                 os.environ['S3_ENDPOINT_INTERNAL']), **options)

    def ensure_bucket(self) -> None:
        from botocore.exceptions import ClientError
        try:
            self._internal.head_bucket(Bucket=self.bucket)
        except ClientError:
            self._internal.create_bucket(Bucket=self.bucket)

    def put(self, object_key: str, source: BinaryIO, media_type: str, file_name: str) -> None:
        # Заголовок зберігається з об’єктом: не всі S3-сумісні сховища виконують response-content-disposition.
        self._internal.upload_fileobj(source, self.bucket, object_key, ExtraArgs={
            'ContentType': media_type, 'ContentDisposition': _disposition(file_name)})

    def delete(self, object_key: str) -> None:
        self._internal.delete_object(Bucket=self.bucket, Key=object_key)

    def presign_get(self, object_key: str, file_name: str, media_type: str, expires_s: int) -> str:
        return self._public.generate_presigned_url('get_object', ExpiresIn=expires_s, Params={
            'Bucket': self.bucket, 'Key': object_key, 'ResponseContentType': media_type,
            'ResponseContentDisposition': _disposition(file_name)})


def _disposition(file_name: str) -> str:
    return f"attachment; filename*=UTF-8''{quote(file_name)}"


def measure(source: BinaryIO, max_bytes: int) -> tuple[int, str]:
    """Розмір і SHA-256 уже отриманого файла; повертає курсор на початок."""
    size, digest = 0, hashlib.sha256()
    while chunk := source.read(CHUNK_BYTES):
        size += len(chunk)
        if size > max_bytes:
            raise QuotaExceeded()
        digest.update(chunk)
    source.seek(0)
    return size, digest.hexdigest()


def clean_file_name(raw: str | None) -> str:
    name = re.split(r'[\\/]', raw or '')[-1]
    name = ''.join(ch for ch in unicodedata.normalize('NFC', name) if unicodedata.category(ch)[0] != 'C').strip()
    name = name.lstrip('.') or 'attachment.bin'
    return name[:200]


class AttachmentService:
    def __init__(self, object_store: ObjectStore, progress_reader: ProgressPort, audit_writer: AuditWriter,
                 link_ttl_s: int | None = None, max_bytes: int | None = None):
        self._store = object_store
        self._progress = progress_reader
        self._audit = audit_writer
        self._ttl = link_ttl_s or int(os.getenv('ATTACHMENT_LINK_TTL_S', DEFAULT_ATTACHMENT_LINK_TTL_S))
        self._max_bytes = max_bytes or int(os.getenv('ATTACHMENT_MAX_BYTES', DEFAULT_ATTACHMENT_MAX_BYTES))

    def store_attachment(self, task_id: str, owner_id: str, file) -> AttachmentView:
        """file: об’єкт із .filename, .content_type і .file (FastAPI UploadFile).

        Квота → staged → запис об’єкта → ready з розміром і контрольною сумою; збій сховища → failed.
        Учасник бачить лише ready.
        """
        file_name = clean_file_name(getattr(file, 'filename', None))
        declared = (getattr(file, 'content_type', None) or '').split(';')[0].strip().lower()
        media_type = declared if declared in SAFE_MEDIA_TYPES else 'application/octet-stream'
        attachment_id = str(uuid4())
        with connect() as tx:
            task = store.find_task(tx, task_id)
            if task is None:
                raise DomainError(ReasonCode.NOT_FOUND, 'Завдання не знайдено.')
            event = store.owned_event(tx, task.event_id, owner_id)
            if event.published:
                raise DomainError(ReasonCode.INVALID_TRANSITION, 'Вкладення додаються до публікації події.')
            try:
                size, checksum = measure(file.file, self._max_bytes)
            except QuotaExceeded as exc:
                raise DomainError(ReasonCode.QUOTA_EXCEEDED, f'Файл перевищує ліміт {self._max_bytes} байтів.') from exc
            object_key = f'events/{event.event_id}/tasks/{task_id}/{attachment_id}'
            tx.execute('''INSERT INTO attachments (attachment_id, task_id, file_name, media_type, object_key, status)
                          VALUES (%s,%s,%s,%s,%s,'staged')''',
                       (attachment_id, task_id, file_name, media_type, object_key))
        try:
            self._store.put(object_key, file.file, media_type, file_name)
        except Exception as exc:
            with connect() as tx:
                tx.execute("UPDATE attachments SET status='failed' WHERE attachment_id=%s", (attachment_id,))
            raise DomainError(ReasonCode.SERVICE_UNAVAILABLE, 'Сховище файлів недоступне; спробуйте ще раз.') from exc
        with connect() as tx:
            tx.execute('''UPDATE attachments SET status='ready', size_bytes=%s, checksum_sha256=%s
                          WHERE attachment_id=%s''', (size, checksum, attachment_id))
            self._audit.record(AuditAction.ATTACHMENT_SAVED, attachment_id, owner_id, task.event_id,
                               current_request_id(), tx)
        return AttachmentView(attachment_id=attachment_id, file_name=file_name, size_bytes=size)

    def issue_link(self, task_id: str, attachment_id: str, user_id: str, at: datetime) -> AttachmentLink:
        """Перевірка прав на сервері при кожному запиті; строк — TTL, але не довше за end_at."""
        with connect() as tx:
            row = tx.execute('''SELECT a.object_key, a.file_name, a.media_type, t.task_id
                                FROM attachments a JOIN tasks t USING (task_id)
                                WHERE a.attachment_id=%s AND a.task_id=%s AND a.status='ready' ''',
                             (attachment_id, task_id)).fetchone()
            if row is None:
                raise DomainError(ReasonCode.NOT_FOUND, 'Файл не знайдено.')
            task = store.find_task(tx, task_id)
            event = store.visible_event(tx, task.event_id, user_id)
            viewer = resolve_viewer(tx, event, user_id)
        expires_at = at + timedelta(seconds=self._ttl)
        if not viewer.is_owner:
            if at < event.start_at:
                raise DomainError(ReasonCode.EVENT_NOT_OPEN, 'Матеріали стануть доступні після старту.')
            if at >= event.end_at:
                raise DomainError(ReasonCode.EVENT_CLOSED, 'Змагання завершилось; посилання не видаються.')
            solved = solved_for(self._progress, event.event_id, viewer)
            if access_for(viewer, task, event, solved, at) != AccessStatus.OPEN:
                raise DomainError(ReasonCode.TASK_LOCKED, 'Завдання ще закрите.')
            expires_at = min(expires_at, event.end_at)
        object_key, file_name, media_type, _ = row
        # Перевірка сесії/доступу може зайняти кілька секунд. Тривалість
        # обчислюємо на час підписання, а не на початок HTTP-запиту.
        issued = max(at, datetime.now(timezone.utc))
        while (expires_s := math.floor((expires_at - issued).total_seconds())) >= 1:
            url = self._store.presign_get(object_key, file_name, media_type, expires_s)
            signed_by = max(issued, datetime.now(timezone.utc).replace(microsecond=0))
            bound = signed_by + timedelta(seconds=expires_s)
            if bound <= expires_at:
                return AttachmentLink(download_url=url, expires_at=bound)
            # SigV4 рахує цілі секунди. Підпис перетнув межу секунди:
            # цей URL не передаємо; зменшуємо TTL, доки ще є час.
            issued = signed_by
        raise DomainError(ReasonCode.EVENT_CLOSED, 'До закриття доступу залишилось менше секунди.')

    def list_attachments(self, task_id: str, owner_id: str) -> list[tuple[AttachmentView, AttachmentStatus]]:
        """Для панелі організатора: усі вкладення зі станом, зокрема staged/failed."""
        with connect() as tx:
            task = store.find_task(tx, task_id)
            if task is None:
                raise DomainError(ReasonCode.NOT_FOUND, 'Завдання не знайдено.')
            store.owned_event(tx, task.event_id, owner_id)
            rows = tx.execute('''SELECT attachment_id, file_name, size_bytes, status FROM attachments
                                 WHERE task_id=%s ORDER BY file_name, attachment_id''', (task_id,)).fetchall()
        return [(AttachmentView(attachment_id=a, file_name=n, size_bytes=s), AttachmentStatus(st)) for a, n, s, st in rows]
