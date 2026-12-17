"""Plugin registries enabling 'Add first, Prune later' (先做加法，再做减法)."""

from __future__ import annotations

from typing import Any, Callable, TypeVar

T = TypeVar("T")


class PluginRegistry:
    """Generic named registry for strategies, providers, filters, and adapters."""

    def __init__(self, category: str) -> None:
        self.category = category
        self._items: dict[str, type[Any]] = {}

    def register(self, name: str) -> Callable[[type[T]], type[T]]:
        def decorator(cls: type[T]) -> type[T]:
            if name in self._items:
                raise ValueError(f"Duplicate {self.category} plugin registered: {name}")
            self._items[name] = cls
            return cls

        return decorator

    def get(self, name: str) -> type[Any]:
        if name not in self._items:
            available = ", ".join(sorted(self._items))
            raise KeyError(f"Unknown {self.category} '{name}'. Available: [{available}]")
        return self._items[name]

    def create(self, name: str, **kwargs: Any) -> Any:
        return self.get(name)(**kwargs)

    def list_names(self) -> list[str]:
        return sorted(self._items.keys())


strategy_registry = PluginRegistry("strategy")
provider_registry = PluginRegistry("data_provider")
execution_registry = PluginRegistry("execution_adapter")
notifier_registry = PluginRegistry("notifier")
