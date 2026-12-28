"""Чтение топологии проекта поверх скриптового моста.

Тонкая обёртка: транспорт целиком в `ScriptBridge`, здесь только связывание
его с протоколом топологии. Дублировать проверки моста (маркер завершения,
рост модельного времени, возврат прежнего скрипта) нельзя — иначе они начнут
расходиться, и при отказе будет не понять, что сломалось: транспорт или проба.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Optional

from ..topology import Topology, build_topology_probe, parse_topology
from .script_bridge import ScriptBridge

if TYPE_CHECKING:
    from .com_client import COMClient


def read_topology(client: "COMClient", project_id: int,
                  result_path: Path, *,
                  container_id: Optional[int] = None) -> Topology:
    """Прочитать топологию контейнера проекта.

    Файл по `result_path` — рабочий: мост пишет в него результат пробы и
    удаляет прежний. Без `container_id` проба читает текущий контейнер
    страницы (`getcurrentcontainer`) - совместимая форма скрипта страницы,
    не проверенная в глобальном макросе. Явный `container_id` задаёт
    контейнер литералом в теле пробы.
    """
    result = ScriptBridge(client, project_id).run_probe(
        build_topology_probe(container_id=container_id), result_path)
    return parse_topology("\n".join(result.lines))
