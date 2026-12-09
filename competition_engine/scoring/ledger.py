from competition_engine.catalog.modules import ModuleRegistry, build_module_registry
from competition_engine.contracts.transaction import Transaction
from competition_engine.contracts.types import ApplyResult, CheckedSubmission, ScoringConfig, SolvedTaskSet

from .db import connect


class ScoreLedger:
    def __init__(self, module_registry: ModuleRegistry | None = None):
        self._modules = module_registry or build_module_registry()

    def apply_checked(self, fact: CheckedSubmission, tx: Transaction) -> ApplyResult:
        """Залік у транзакції worker. Статус подання і COMMIT належать caller-у."""
        task = (fact.event_id, fact.task_id)
        if not fact.correct:
            row = tx.execute('SELECT unique_solves FROM task_scores WHERE event_id=%s AND task_id=%s', task).fetchone()
            return ApplyResult(new_solve=False, winner_changed=False, unique_solves=row[0] if row else 0)

        tx.execute('''INSERT INTO task_scores (event_id, task_id) VALUES (%s,%s)
                      ON CONFLICT (task_id) DO NOTHING''', task)
        locked = tx.execute('''SELECT unique_solves, winner_entry_id, first_submission_id
                               FROM task_scores WHERE event_id=%s AND task_id=%s FOR UPDATE''', task).fetchone()
        if locked is None:
            raise ValueError('Завдання не належить події перевіреного факту')
        count, winner_id, first_id = locked

        # Окремий запит ПІСЛЯ блокування: за READ COMMITTED бачить також Solve,
        # який щойно зафіксував worker, завершення якого ми чекали.
        context = tx.execute('''
            SELECT e.module_key, e.module_version, t.scoring_config, prev.received_at, prev.ingress_id, prev.submission_id,
                   first_attempt.received_at, first_attempt.ingress_id
              FROM submissions AS incoming
              JOIN tasks AS t USING (event_id, task_id)
              JOIN events AS e ON e.event_id=t.event_id AND e.config_version=t.config_version
              LEFT JOIN solves AS s ON s.task_id=t.task_id AND s.entry_id=incoming.entry_id
              LEFT JOIN submissions AS prev ON prev.submission_id=s.earliest_correct_submission_id
              LEFT JOIN submissions AS first_attempt ON first_attempt.submission_id=%s
             WHERE incoming.event_id=%s AND incoming.task_id=%s AND incoming.entry_id=%s
               AND incoming.submission_id=%s AND incoming.received_at=%s AND incoming.ingress_id=%s
               AND incoming.correct IS NOT FALSE AND e.published_at IS NOT NULL
        ''', (first_id, *task, fact.entry_id, fact.submission_id, fact.received_at, fact.ingress_id)).fetchone()
        if context is None:
            raise ValueError('Факт не відповідає поданню або опублікованій конфігурації завдання')
        module_key, module_version, config, prev_at, prev_ingress, prev_id, first_at, first_ingress = context

        # Unicode-порядок Python збігається з побайтовим COLLATE "C" для UTF-8.
        earliest_key = (fact.received_at, fact.ingress_id, fact.submission_id)
        new_solve = prev_id is None
        if not new_solve and earliest_key >= (prev_at, prev_ingress, prev_id):
            return ApplyResult(new_solve=False, winner_changed=False, unique_solves=count)

        is_first = first_id is None or earliest_key < (first_at, first_ingress, first_id)
        winner_changed = is_first and winner_id != fact.entry_id
        if is_first:
            winner_id, first_id = fact.entry_id, fact.submission_id
        if new_solve:
            count += 1
        # psycopg повертає jsonb як dict, транзакція worker-а (SQLAlchemy + asyncpg) — як текст JSON.
        scoring = ScoringConfig.model_validate_json(config) if isinstance(config, str) \
            else ScoringConfig.model_validate(config)
        module = self._modules.get_module(module_key, module_version)
        ordinary_value = module.score(count, False, scoring)

        if new_solve:
            tx.execute('''INSERT INTO solves (event_id, task_id, entry_id, earliest_correct_submission_id)
                          VALUES (%s,%s,%s,%s)''', (*task, fact.entry_id, fact.submission_id))
        else:
            tx.execute('''UPDATE solves SET earliest_correct_submission_id=%s
                          WHERE task_id=%s AND entry_id=%s''', (fact.submission_id, fact.task_id, fact.entry_id))
        tx.execute('''UPDATE task_scores
                         SET unique_solves=%s, winner_entry_id=%s, first_submission_id=%s,
                             ordinary_value=%s, revision=revision+1
                       WHERE task_id=%s''', (count, winner_id, first_id, ordinary_value, fact.task_id))
        return ApplyResult(new_solve=new_solve, winner_changed=winner_changed, unique_solves=count)

    def get_solved_tasks(self, event_id: str, entry_id: str) -> SolvedTaskSet:
        with connect() as tx:
            rows = tx.execute('''SELECT task_id FROM solves WHERE event_id=%s AND entry_id=%s
                                 ORDER BY task_id COLLATE "C"''', (event_id, entry_id))
            return SolvedTaskSet(event_id=event_id, entry_id=entry_id, solved_tasks=[row[0] for row in rows])
