"""ModuleRegistry: довірені реалізації тематичних модулів і схеми їхніх параметрів."""
from competition_engine.config import Settings
from competition_engine.contracts import models as intake
from competition_engine.contracts.enums import ReasonCode as IntakeReasonCode
from competition_engine.contracts.errors import CompetitionError, DomainError
from competition_engine.contracts.modules import CompetitionModule
from competition_engine.contracts.types import ModuleView, Modules, ReasonCode
from competition_engine.modules.ctf.checker import ExactFlagChecker
from competition_engine.modules.ctf.module import CtfModule
from competition_engine.modules.numeric.module import NumericModule

# Автономний intake історично закріплює ту саму реалізацію CTF під номером 1.0.0.
_INTAKE_VERSION_PINS = {('ctf', '1.0.0', '1.0.0'): ('ctf', '1', '1')}


class ModuleRegistry:
    def __init__(self, modules: list[CompetitionModule]):
        self._modules = {(m.module_key, m.version): m for m in modules}
        self._current = {m.module_key: m for m in modules}  # остання зареєстрована версія ключа

    def get_module(self, module_key: str, version: str | None = None) -> CompetitionModule:
        module = self._current.get(module_key) if version is None else self._modules.get((module_key, version))
        if module is None:
            raise DomainError(ReasonCode.INVALID_INPUT, f'Модуль {module_key} {version or ""} не зареєстровано'.strip())
        return module

    def for_intake_config(self, config: intake.StoredTaskConfig) -> CompetitionModule:
        pin = (config.module_key, config.module_version, config.checker_version)
        key, version, checker_version = _INTAKE_VERSION_PINS.get(pin, pin)
        module = self._modules.get((key, version))
        if (module is None or module.checker_version != checker_version
                or config.checker_type not in module.checker_types):
            raise CompetitionError(IntakeReasonCode.INVALID_INPUT, 'Непідтримувані модуль, версія або тип перевірки.')
        return module

    def list_modules(self) -> Modules:
        return Modules(items=[ModuleView(module_key=m.module_key, version=m.version,
                                         checker_types=list(m.checker_types), config_schema=m.config_schema)
                              for _, m in sorted(self._modules.items())])


def build_module_registry(settings: Settings | None = None) -> ModuleRegistry:
    """Усі процеси складають один набір версій; лише джерело ключа CTF залежить від профілю."""
    return ModuleRegistry([CtfModule(ExactFlagChecker(settings=settings)), NumericModule()])
