"""Тела операций языкового слоя — сборка строк встроенного языка, без COM.

Здесь только текст: как собрать скрипт для выгрузки модели, её загрузки и
инжектирования субмодели. Доставка и проверка — `core/script_bridge.py`
(`run_page_script`), разбор исхода — `script_probe.classify_page_result`.

Правила экранирования измерены 2026-09-29 на поставке 2.26.6.23:
кавычка задаётся `chr(34)` (удвоение `""` даёт пустую строку, обратный слэш не
экранирует), перевод строки — константой `CLRF`.
"""

from __future__ import annotations

from typing import Optional

#: Код типа объекта «Субмодель» в `createprimitiv` (`otSubModel`).
SUBMODEL_OBJECT_CODE = 102

#: Точки пустой субмодели — те же, что в демонстрационном примере вендора.
EMPTY_SUBMODEL_POINTS = "[(0, 0), (-16, 0), (0, -16), (0, 16)]"


def _context_id(name: str, value: Optional[int]) -> Optional[str]:
    """Проверить явный контекстный идентификатор и вернуть его литерал."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"{name}: ожидается целый идентификатор, получено {value!r}")
    if value <= 0:
        raise ValueError(
            f"{name}: идентификатор должен быть положительным, "
            f"получено {value!r}")
    return str(value)


def to_language_literal(text: str) -> str:
    """Собрать строковый литерал встроенного языка из произвольного текста.

    Кавычка внутри литерала недопустима как есть, поэтому текст режется по
    кавычкам, а сами кавычки подставляются `chr(34)`. Перевод строки — `CLRF`:
    строковый литерал в языке не может занимать несколько строк.

    Пустые куски выбрасываются: `"" + ...` язык примет, но лишние склейки
    прячут настоящую длину выражения при отладке.
    """
    chunks: list[str] = []
    for line_index, line in enumerate(text.split("\n")):
        if line_index:
            chunks.append("CLRF")
        for piece_index, piece in enumerate(line.split('"')):
            if piece_index:
                chunks.append("chr(34)")
            if piece:
                chunks.append(f'"{piece}"')
    return " + ".join(chunks)


def build_export_model_text_body(artifact_path: str, *,
                                 project_id: Optional[int] = None) -> str:
    """Тело выгрузки модели: `savemodeltofile` в файл-артефакт.

    Контекст проекта можно задать явно (`project_id`): тогда идентификатор
    стоит в теле литералом. Без него сохраняется прежняя совместимая форма с
    `getcurrentprojectid` - она рассчитана на скрипт страницы, а её
    пригодность в глобальном макросе не проверена: функция доступна в
    графическом контексте страницы, и переносить её в макрос по догадке
    нельзя.
    """
    project = _context_id("project_id", project_id) or "getcurrentprojectid"
    return f'savemodeltofile({project}, "{_path(artifact_path)}");'


def build_import_model_text_body(model_text: str, *,
                                 project_id: Optional[int] = None) -> str:
    """Тело загрузки модели: объявление кортежа и `createmodel`.

    Форма взята из демонстрационных проектов вендора: `const model : ( … );` —
    это не строка, а запись языка, введённая в текст скрипта.

    Контекст проекта задаётся явно (`project_id`) или, по совместимости,
    берётся `getcurrentprojectid`: прежняя форма рассчитана на скрипт
    страницы, а в глобальном макросе её пригодность не проверялась.

    **Текст из `savemodeltofile` приходит уже обёрнутым** в `( … )` — это
    выгрузка контейнера целиком. Двойная обёртка (`const model : ( ( … ) );`)
    не компилируется, причём среда об этом молчит: замер 2026-09-29 показал
    именно это — выгрузка как есть не собиралась, а она же без внешней скобки
    собиралась и создавала объекты. Поэтому внешняя скобка распознаётся и
    повторно не добавляется.

    **Пины блоков «Язык программирования» импорт не пересобирает.** `createmodel`
    их не генерирует (замер 01.10.2026: у свежего PL-блока один дефолтный
    вход, провода к остальным пинам создаются половинками молча), их даёт
    `reinitlangblock`. Автоматический обход с пересборкой здесь сознательно не
    делается: пересборка пинов измеренно **неполна для объявлений с размером**
    (`a[3]: array` даёт два входа вместо трёх — замер 02.10.2026), а цикл
    затронул бы и уже настроенные блоки — потеря пина у существующего блока
    молча остановила бы расчёт всей модели. Свежие PL-блоки доводятся
    осознанно: перезаписью скрипта (`set_block_script` в сервере —
    «setprop + reinitlangblock») или вызовом `reinitlangblock` в
    `run_page_script`.
    """
    project = _context_id("project_id", project_id) or "getcurrentprojectid"
    text = model_text.strip()
    model = text if text.startswith("(") and text.endswith(")") \
        else f"(\n{text}\n)"
    return (f"const model : {model};\n"
            f"createmodel({project}, model);")


def build_inject_submodel_script_body(
        injected_script: str,
        submodel_code: int = SUBMODEL_OBJECT_CODE,
        *,
        container_id: Optional[int] = None) -> str:
    """Тело инжектирования: пустая субмодель, скрипт и переинициализация.

    Порядок обязателен и измерен 2026-09-29: без `reinitsubmodel` присвоенный
    скрипт **не компилируется**, и снаружи это выглядит как «присвоили — и
    ничего не происходит», без сообщений.

    `container_id` задаёт явный контейнер страницы третьим аргументом
    `createprimitiv` (форма из справки языка). Без него сохраняется прежняя
    совместимая форма без контейнера: она рассчитана на текущий графический
    контекст скрипта страницы, а в глобальном макросе не проверена.
    """
    container = _context_id("container_id", container_id)
    if container is None:
        create = (
            f"objid = createprimitiv({submodel_code}, "
            f"{EMPTY_SUBMODEL_POINTS});\n")
    else:
        create = (
            f"objid = createprimitiv({submodel_code}, "
            f"{EMPTY_SUBMODEL_POINTS}, {container});\n")
    return (
        create
        + f'setprop(objid, "script", {to_language_literal(injected_script)});\n'
        + "reinitsubmodel(objid);"
    )


def _path(path: str) -> str:
    """Путь внутри литерала: прямые слэши, без кавычек и переводов строки."""
    if '"' in path or "\n" in path or "\r" in path:
        raise ValueError(
            f"путь не может содержать кавычку или перевод строки: {path!r}")
    return path.replace("\\", "/")
