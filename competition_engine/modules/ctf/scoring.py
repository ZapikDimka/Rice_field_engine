from competition_engine.contracts.types import ScoringConfig


class CtfScoringPolicy:
    def score(self, unique_solves: int, is_first: bool, scoring_config: ScoringConfig) -> int:
        if unique_solves < 0:
            raise ValueError('Кількість розв’язань не може бути від’ємною')
        if unique_solves == 0:
            return 0
        if is_first:
            return scoring_config.first_points
        if unique_solves == 1:
            return 0  # Ще немає жодного звичайного розв’язання.
        return max(scoring_config.floor, scoring_config.base_points - scoring_config.decay * (unique_solves - 2))
