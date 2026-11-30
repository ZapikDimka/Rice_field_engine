from .publisher import FinalizationBlocked, LeaderboardPublisher


class EventFinalizer:
    def __init__(self):
        self._publisher = LeaderboardPublisher()

    def try_finalize(self, event_id: str) -> bool:
        """True означає, що існує готова фінальна версія (зокрема після повтору)."""
        try:
            self._publisher.publish_snapshot(event_id, final=True)
        except FinalizationBlocked:
            return False
        return True
