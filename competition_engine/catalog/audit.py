"""AuditWriter: журнал змін у транзакції власника операції. Тіла, сесії й секрети не пишуться."""
from uuid import uuid4

from competition_engine.contracts.transaction import Transaction
from competition_engine.contracts.types import AuditAction


class AuditWriter:
    def record(self, action: AuditAction, object_id: str | None, actor_id: str | None,
               event_id: str | None, request_id: str, tx: Transaction) -> None:
        tx.execute('''INSERT INTO audit_records (audit_id, actor_id, event_id, action, object_id, request_id)
                      VALUES (%s,%s,%s,%s,%s,%s)''',
                   (str(uuid4()), actor_id, event_id, AuditAction(action).value, object_id, request_id))
