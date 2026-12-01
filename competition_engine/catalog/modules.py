"""ModuleRegistry: довірені реалізації тематичних модулів і схеми їхніх параметрів."""
from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.modules import CompetitionModule
from competition_engine.contracts.types import ModuleView, Modules, ReasonCode


class ModuleRegistry:
    def __init__(self, modules: list[CompetitionModule]):
        self._modules = {(m.module_key, m.version): m for m in modules}
        self._current = {m.module_key: m for m in modules}  # остання зареєстрована версія ключа

    def get_module(self, module_key: str, version: str | None = None) -> CompetitionModule:
        module = self._current.get(module_key) if version is None else self._modules.get((module_key, version))
        if module is None:
            raise DomainError(ReasonCode.INVALID_INPUT, f'Модуль {module_key} {version or ""} не зареєстровано'.strip())
        return module

    def list_modules(self) -> Modules:
        return Modules(items=[ModuleView(module_key=m.module_key, version=m.version,
                                         checker_types=list(m.checker_types), config_schema=m.config_schema)
                              for _, m in sorted(self._modules.items())])
