"""Ядро библиотеки: COM-клиент и объекты проекта.

Публичные имена загружаются лениво: импорт пакета `simintech_api.core` или
его подмодулей не должен тянуть comtypes вне COM-режима.
"""

import importlib
from typing import Any, Dict, List, Tuple

_LAZY_EXPORTS: Dict[str, Tuple[str, str]] = {
    "COMClient": (".com_client", "COMClient"),
    "Project": (".project", "Project"),
    "Page": (".page", "Page"),
    "Block": (".block", "Block"),
    "Port": (".port", "Port"),
    "Wire": (".wire", "Wire"),
    "Pack": (".pack", "Pack"),
    "Signal": (".signal", "Signal"),
    "Simulation": (".simulation", "Simulation"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}")
    module_name, attr = target
    module = importlib.import_module(module_name, __name__)
    return getattr(module, attr)


def __dir__() -> List[str]:
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "COMClient",
    "Project",
    "Page",
    "Block",
    "Port",
    "Wire",
    "Signal",
    "Simulation",
    "Pack",
]
