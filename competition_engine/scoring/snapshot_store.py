from dataclasses import dataclass

from competition_engine.contracts.types import LeaderboardPage, LeaderboardRow, LeaderboardSnapshot


class SnapshotNotFound(LookupError):
    pass


@dataclass(frozen=True, slots=True)
class StoredSnapshot:
    snapshot: LeaderboardSnapshot
    page_size: int
    total_entries: int

    @property
    def pages(self) -> int:
        return max(1, (self.total_entries + self.page_size - 1) // self.page_size)

    def page(self, number, rows) -> LeaderboardPage:
        return LeaderboardPage(
            event_id=self.snapshot.event_id, version=self.snapshot.version,
            built_at=self.snapshot.built_at, final=self.snapshot.final,
            page=number, page_size=self.page_size, total_entries=self.total_entries,
            rows=[LeaderboardRow(entry_id=e, display_name=n, points=p, firsts=f, solves=s, rank=r)
                  for e, n, p, f, s, r in rows],
        )


def find_snapshot(tx, event_id: str, version: int | None = None) -> StoredSnapshot | None:
    sql = '''SELECT snapshot_id, event_id, version, built_at, final, status, page_size, total_entries
             FROM leaderboard_snapshots WHERE event_id = %s AND status = 'ready' '''
    if version is None:
        row = tx.execute(sql + 'ORDER BY version DESC LIMIT 1', (event_id,)).fetchone()
    else:
        row = tx.execute(sql + 'AND version = %s', (event_id, version)).fetchone()
    if row is None:
        return None
    return StoredSnapshot(LeaderboardSnapshot(snapshot_id=row[0], event_id=row[1], version=row[2],
                                               built_at=row[3], final=row[4], status=row[5]), row[6], row[7])


ORDERED_ROWS = '''SELECT entry_id, display_name, points, firsts, solves, rank
                  FROM leaderboard_snapshot_rows WHERE snapshot_id = %s ORDER BY rank, entry_id'''


def read_page(tx, stored: StoredSnapshot, number: int) -> LeaderboardPage:
    rows = ()
    if stored.total_entries and number <= stored.pages:
        rows = tx.execute(ORDERED_ROWS + ' LIMIT %s OFFSET %s',
                          (stored.snapshot.snapshot_id, stored.page_size,
                           (number - 1) * stored.page_size)).fetchall()
    return stored.page(number, rows)
