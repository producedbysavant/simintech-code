"""База сигналов SimInTech (SDB): разбор XML-выгрузки.

База трёхуровневая: Категория → Группа → Сигнал. Полное имя сигнала
собирается как ``<группа>_<сигнал>``; для поиска индексируется и составной
ключ ``<категория>.<группа>.<имя>``.

Поддерживается два режима: разбор готового XML-экспорта (не требует SimInTech)
и выгрузка базы в XML макросом (требует CLI или COM).

Структура XML и экспорт макросом описаны в `automation/signal-db.md`.
Перенесено из репозитория `simintech-connector` (заархивирован 2026-09-10).
"""
from __future__ import annotations

import os
import re
import time

# defusedxml, а не stdlib: обычный xml.etree разворачивает DTD-сущности, из-за
# чего документ вида «billion laughs» съедает память, а внешние сущности дают
# XXE. Выгрузки SimInTech DOCTYPE не содержат, поэтому строгий режим их не ломает.
import defusedxml.ElementTree as ET
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional

from .headless import (
    ExportSignalDbRequest,
    HeadlessConfig,
    HeadlessError,
    HeadlessExecutor,
    ProcessFactory,
    PublicationStatus,
)
from .headless.workspace import is_within
from .pak import load_pack
from .exceptions import PackError


@dataclass
class SDBSignalInfo:
    """Информация о сигнале в БД."""
    name: str
    caption: str
    category: str
    group: str
    data_type: int = 0
    mode: int = 0
    value: str = ""
    fconstant: str = "0"
    full_name: str = ""


@dataclass
class GroupInfo:
    """Информация о группе сигналов."""
    name: str
    category: str
    signals: list[SDBSignalInfo] = field(default_factory=list)


@dataclass
class CategoryInfo:
    """Информация о категории сигналов.

    ``template_signals`` - содержимое ``<signalstemplate>``: **прототип**
    сигналов категории, а не её сигналы. В поставке каждый сигнал группы
    повторяет шаблон (то же имя, то же значение): ``pumps.xml`` - 18 записей
    шаблона и 3 группы по 18 сигналов, ``valves.xml`` - 5 и 3×5, и ни одного
    имени, которого нет в группах. Поэтому шаблон читается отдельно и **не**
    попадает в карту сигналов: иначе счёт удвоился бы (54 → 72 в ``pumps.xml``),
    а поиск находил бы записи, которых в базе нет.
    """
    name: str
    template: str = ""
    template_signals: list[SDBSignalInfo] = field(default_factory=list)
    groups: list[GroupInfo] = field(default_factory=list)


def _strip_quotes(text: Optional[str]) -> str:
    """Убрать кавычки по краям значения из XML базы сигналов.

    Кавычки двух конвенций: одни выгрузки оборачивают значения в бэктики,
    другие - в одинарные кавычки; и то и другое встречается в поставке.
    Внутренние кавычки не трогаются. Раньше снимались только бэктики, и файл с
    одинарными кавычками не разбирался вовсе: ``int('0')`` падал.
    """
    if text is None:
        return ""
    return text.strip().strip("`'").strip()


def _as_int(text: str, default: int = 0) -> int:
    """Целое из значения поля; нечисловое даёт `default`, а не исключение.

    Поля ``type`` и ``mode`` - служебные: непонятное значение в них не повод
    ронять разбор всего файла, но и молчать о нём нельзя, поэтому вызывающий
    видит `default` и может отличить его от разобранного значения.
    """
    try:
        return int(text)
    except (TypeError, ValueError):
        return default


def _local_tag(elem: Any) -> str:
    tag = getattr(elem, "tag", None)
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _children_local(elem: Any, tag: str) -> list[Any]:
    """Дочерние элементы по локальному имени без учёта пространств имён."""
    wanted = tag.lower()
    if elem is None:
        return []
    return [
        child for child in list(elem)
        if _local_tag(child).lower() == wanted
    ]


def _child_local(elem: Any, tag: str) -> Any:
    children = _children_local(elem, tag)
    return children[0] if children else None


def _field(elem: Any, tag: str, default: str = "") -> str:
    """Текст дочернего элемента с удалением кавычек обеих конвенций."""
    child = _child_local(elem, tag)
    val = getattr(child, "text", None) if child is not None else None
    return _strip_quotes(val) if val else default


def _signal_from_element(elem: Any, category: str, group: str,
                         name: str = "") -> "SDBSignalInfo":
    """Собрать запись сигнала из элемента ``<data>``.

    Один разбор на оба места, где встречается ``<data>``: в ``<signals>``
    группы и в ``<signalstemplate>`` категории. Поля у них одинаковые, а
    расхождение между двумя копиями разбора - как раз то, из-за чего шаблон
    раньше не читался вовсе.
    """
    sig_name = name or _field(elem, "name")
    return SDBSignalInfo(
        name=sig_name,
        caption=_field(elem, "caption"),
        category=category,
        group=group,
        data_type=_as_int(_field(elem, "type", "0") or "0"),
        mode=_as_int(_field(elem, "mode", "0") or "0"),
        value=_field(elem, "value"),
        fconstant=_field(elem, "fconstant", "0") or "0",
        full_name=f"{group}_{sig_name}" if group else sig_name,
    )


class SignalDatabase:
    """База данных сигналов SimInTech, загруженная из XML-экспорта.

    Пример:
        >>> db = SignalDatabase.from_xml("signals.xml")
        >>> cats = db.list_categories()
        >>> signals = db.find_signal("M*")
    """

    def __init__(self) -> None:
        self.categories: list[CategoryInfo] = []
        self._signal_map: dict[str, SDBSignalInfo] = {}  # full_name -> SDBSignalInfo
        self._loaded: bool = False
        self._source: str = ""

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @classmethod
    def from_xml(cls, xml_path: str | Path) -> "SignalDatabase":
        """Загрузить БД из XML-файла, экспортированного через dbexporttoxml."""
        db = cls()
        db._source = str(xml_path)
        tree = ET.parse(str(xml_path))
        root = tree.getroot()

        database = _child_local(root, "database")
        if database is None:
            database = root

        for cat_elem in _children_local(database, "category"):
            cat_name = _field(cat_elem, "name")
            cat_template = _field(cat_elem, "nametemplate")

            cat = CategoryInfo(name=cat_name, template=cat_template)

            # <signalstemplate> - прототип сигналов категории (см. CategoryInfo),
            # поэтому он читается, но в _signal_map не попадает.
            tmpl_elem = _child_local(cat_elem, "signalstemplate")
            if tmpl_elem is not None:
                cat.template_signals = [
                    _signal_from_element(elem, cat_name, "", "")
                    for elem in _children_local(tmpl_elem, "data")
                ]

            for group_elem in _children_local(cat_elem, "group"):
                group_name = _field(group_elem, "name")
                group = GroupInfo(name=group_name, category=cat_name)

                signals_elem = _child_local(group_elem, "signals")
                if signals_elem is not None:
                    for signal_elem in _children_local(signals_elem, "data"):
                        sig_name = _field(signal_elem, "name")
                        sig = _signal_from_element(
                            signal_elem, cat_name, group_name, sig_name)
                        group.signals.append(sig)
                        db._signal_map[sig.full_name] = sig
                        db._signal_map[f"{cat_name}.{group_name}.{sig_name}"] = sig

                cat.groups.append(group)
            db.categories.append(cat)

        db._loaded = True
        return db

    def list_categories(self) -> list[dict[str, Any]]:
        """Список всех категорий."""
        return [
            {
                "name": c.name,
                "template": c.template,
                "group_count": len(c.groups),
                "signal_count": sum(len(g.signals) for g in c.groups),
                "template_signal_count": len(c.template_signals),
            }
            for c in self.categories
        ]

    def category_template(self, category: str) -> list[dict[str, Any]]:
        """Прототип сигналов категории (``<signalstemplate>``), не её сигналы.

        Возвращает схему, по которой в редакторе набираются сигналы группы;
        в базе таких сигналов может и не быть, поэтому их нет ни в
        ``list_signals``, ни в ``find_signal``. Пустой список - у категории
        шаблона нет (это обычное состояние, а не ошибка).
        """
        for cat in self.categories:
            if cat.name == category:
                return [
                    {
                        "name": s.name,
                        "caption": s.caption,
                        "type": s.data_type,
                        "mode": s.mode,
                        "value": s.value,
                    }
                    for s in cat.template_signals
                ]
        return []

    def list_groups(self, category: Optional[str] = None) -> list[dict[str, Any]]:
        """Список групп. Опционально - фильтр по категории."""
        result = []
        for cat in self.categories:
            if category and cat.name != category:
                continue
            for g in cat.groups:
                result.append({
                    "name": g.name,
                    "category": cat.name,
                    "signal_count": len(g.signals),
                })
        return result

    def list_signals(
        self,
        category: Optional[str] = None,
        group: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Список сигналов с опциональной фильтрацией."""
        result = []
        for cat in self.categories:
            if category and cat.name != category:
                continue
            for g in cat.groups:
                if group and g.name != group:
                    continue
                for s in g.signals:
                    result.append({
                        "name": s.name,
                        "full_name": s.full_name,
                        "group": g.name,
                        "category": cat.name,
                        "caption": s.caption,
                        "type": s.data_type,
                        "value": s.value,
                    })
        return result

    def find_signal(self, pattern: str) -> list[dict[str, Any]]:
        """Поиск сигналов по имени/полному имени (поддерживает *).

        Безопасен к ReDoS: * конвертируется в [^.]*, а не в .*.
        """
        if len(pattern) > 200:
            pattern = pattern[:200]
        pattern = pattern.lower()
        # * -> [^.]* предотвращает catastrophic backtracking
        safe = "".join("[^.]*" if c == "*" else re.escape(c) for c in pattern)
        try:
            regex = re.compile(safe)
        except re.error:
            regex = re.compile(re.escape(pattern))

        seen: set[str] = set()
        result = []
        for full_name, sig in self._signal_map.items():
            if regex.search(full_name.lower()):
                if sig.full_name in seen:
                    continue
                seen.add(sig.full_name)
                result.append({
                    "name": sig.name,
                    "full_name": sig.full_name,
                    "group": sig.group,
                    "category": sig.category,
                    "caption": sig.caption,
                    "type": sig.data_type,
                    "value": sig.value,
                })
        return result

    def get_signal_info(self, full_name: str) -> Optional[dict[str, Any]]:
        """Получить детальную информацию о сигнале по полному имени."""
        sig = self._signal_map.get(full_name)
        if sig is None:
            # Try searching
            for fn, s in self._signal_map.items():
                if s.name == full_name or fn.endswith(f".{full_name}"):
                    sig = s
                    break
        if sig is None:
            return None

        return {
            "name": sig.name,
            "full_name": sig.full_name,
            "group": sig.group,
            "category": sig.category,
            "caption": sig.caption,
            "type": sig.data_type,
            "mode": sig.mode,
            "value": sig.value,
            "fconstant": sig.fconstant,
        }

    def get_signals_by_type(self, data_type: int) -> list[dict[str, Any]]:
        """Получить все сигналы определённого типа."""
        result = []
        for sig in self._signal_map.values():
            if sig.data_type == data_type:
                result.append({
                    "name": sig.name,
                    "full_name": sig.full_name,
                    "group": sig.group,
                    "category": sig.category,
                    "caption": sig.caption,
                    "type": sig.data_type,
                    "value": sig.value,
                })
        return result

    def get_statistics(self) -> dict[str, Any]:
        """Статистика по БД."""
        categories = len(self.categories)
        groups = sum(len(c.groups) for c in self.categories)
        # Уникальные сигналы через full_name (каждый сигнал хранится
        # под двумя ключами: group_name и category.group.name)
        unique: set[str] = set()
        types: dict[int, int] = {}
        for sig in self._signal_map.values():
            if sig.full_name not in unique:
                unique.add(sig.full_name)
                types[sig.data_type] = types.get(sig.data_type, 0) + 1
        signals = len(unique)

        return {
            "categories": categories,
            "groups": groups,
            "signals": signals,
            "types": types,
            "source": self._source,
        }


def _escape_macro_str(s: str) -> str:
    """Экранировать строку для вставки в макрос SimInTech.

    В макроязыке строки в двойных кавычках, кавычка внутри -
    удваивается (как в Pascal).
    """
    return s.replace('"', '""')


def _select_pack_member(project_file: str) -> int:
    """Выбрать валидного участника пакета и вернуть его индекс в пакете.

    Приоритет у активного участника с существующим проектным файлом; если
    активных нет - первый валидный. Пакет без валидного участника даёт отказ
    до запуска, а не передачу заведомо невалидного идентификатора в макрос.
    """
    try:
        pack = load_pack(Path(project_file))
    except (PackError, OSError) as exc:
        raise RuntimeError(
            f"Ошибка экспорта БД: пакет не разобран: {exc}") from exc
    if not pack.projects:
        raise RuntimeError(
            "Ошибка экспорта БД: в пакете нет проектов-участников")
    valid: list[tuple[int, object, Path]] = []
    for position, member in enumerate(pack.projects):
        resolved = pack.resolve(member)
        if resolved is None:
            continue
        if not resolved.is_file():
            continue
        if resolved.suffix.lower() not in (".prt", ".xprt"):
            continue
        valid.append((position, member, resolved))
    if not valid:
        raise RuntimeError(
            "Ошибка экспорта БД: в пакете нет валидного участника "
            "(проект отсутствует, путь вне каталога или не проектный файл)")
    active = [
        item for item in valid
        if getattr(item[1], "active", None) is True
    ]
    chosen = (active or valid)[0]
    return chosen[0]


def _find_child_local(elem: Any, name: str) -> Any:
    """Найти дочерний элемент по локальному имени (без учёта пространств имён)."""
    wanted = name.lower()
    for child in list(elem):
        tag = getattr(child, "tag", None)
        if isinstance(tag, str) and tag.rsplit("}", 1)[-1].lower() == wanted:
            return child
    return None


def _validate_sdb_artifact(path: Path) -> SignalDatabase:
    """Разобрать XML как базу сигналов и проверить её структуру.

    `SignalDatabase.from_xml` принимает любой хорошо сформированный XML
    (например, `<foo/>`) и выставляет `is_loaded=True`. Здесь дополнительно
    требуется корень `Header`/`root`/`database`, элемент `database` и хотя бы
    одна `category`.
    """
    try:
        tree = ET.parse(str(path))
    except Exception as exc:                                   # noqa: BLE001
        raise ValueError(
            f"XML не разобран: {type(exc).__name__}: {exc}") from exc
    root = tree.getroot()
    root_tag = (
        str(root.tag).rsplit("}", 1)[-1].lower()
        if isinstance(root.tag, str) else "")
    if root_tag == "database":
        database = root
    elif root_tag in ("header", "root"):
        database = _find_child_local(root, "database")
        if database is None:
            raise ValueError(
                "неожиданный XML базы сигналов: нет элемента database")
    else:
        raise ValueError(
            f"неожиданный корень XML базы сигналов: "
            f"{root_tag or root.tag!r}")
    categories = [
        child for child in list(database)
        if isinstance(getattr(child, "tag", None), str)
        and child.tag.rsplit("}", 1)[-1].lower() == "category"
    ]
    if not categories:
        raise ValueError(
            "неожиданный XML базы сигналов: в database нет категорий")
    try:
        database_obj = SignalDatabase.from_xml(path)
    except Exception as exc:                                   # noqa: BLE001
        raise ValueError(
            f"XML не разобран: {type(exc).__name__}: {exc}") from exc
    if not database_obj.is_loaded:
        raise ValueError("XML не загружен в модель БД")
    if len(database_obj.categories) != len(categories):
        raise ValueError(
            "XML базы сигналов: категории потеряны при разборе "
            f"({len(categories)} в XML, {len(database_obj.categories)} "
            "загружено)")
    for source_cat, parsed_cat in zip(categories, database_obj.categories):
        source_groups = _children_local(source_cat, "group")
        if len(source_groups) != len(parsed_cat.groups):
            raise ValueError(
                "XML базы сигналов: группы потеряны при разборе категории "
                f"{parsed_cat.name!r}")
        for source_group, parsed_group in zip(
                source_groups, parsed_cat.groups):
            signals_elem = _child_local(source_group, "signals")
            expected_signals = len(
                _children_local(signals_elem, "data")
            ) if signals_elem is not None else 0
            if expected_signals != len(parsed_group.signals):
                raise ValueError(
                    "XML базы сигналов: сигналы потеряны при разборе группы "
                    f"{parsed_group.name!r}")
    return database_obj


def _remove_just_published(path: Path) -> str:
    """Удалить только что опубликованный неподтверждённый файл."""
    try:
        path.unlink()
        return ""
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"


def export_db_via_macro(
    project_file: str,
    output_path: str,
    mmain_path: Optional[str] = None,
    *,
    config: Optional[HeadlessConfig] = None,
    process_factory: Optional[ProcessFactory] = None,
) -> str:
    """Экспортировать БД сигналов в XML через типизированный макрос headless.

    Экспорт выполняется на изолированной рабочей копии проекта или пакета
    (`HeadlessExecutor`): исходник не открывается напрямую. Для `.prt`/`.xprt`
    макрос открывает и инициализирует проект, для `.pak` - открывает пакет,
    инициализирует его и выбирает валидного участника по индексу; закрытие
    пакета выполняется только при ненулевом идентификаторе.

    Артефакт проверяется: существует, непуст, свежий (записан после начала
    операции), имеет структуру базы сигналов (корень Header/root или
    database, элемент database и хотя бы одна category) и разбирается
    `SignalDatabase.from_xml`. Если проверка не прошла, только что
    опубликованный файл удаляется; путь к неподтверждённому файлу не
    возвращается.

    Целевой файл должен лежать **вне каталога исходного проекта**: headless-
    публикация запрещает запись в исходное дерево, поэтому
    `export_db_via_macro("projects/model.prt", "projects/signals.xml")`
    отклоняется ошибкой до запуска.

    Args:
        project_file: Путь к проекту (.prt/.xprt) или пакету (.pak)
        output_path: Путь для сохранения XML (целевой файл не должен
            существовать и не должен находиться в каталоге исходного
            проекта)
        mmain_path: Путь к mmain.exe (опционально)
        config: headless-конфигурация (тестовый шов)
        process_factory: фабрика процессов (тестовый шов)

    Returns:
        Путь к проверенному XML-файлу
    """
    project_path = Path(project_file)
    if not project_path.is_file():
        raise RuntimeError(
            f"Ошибка экспорта БД: проект не найден: "
            f"{project_path.name}")
    suffix = project_path.suffix.lower()
    if suffix not in (".prt", ".xprt", ".pak"):
        shown = suffix or "без расширения"
        raise RuntimeError(
            f"Ошибка экспорта БД: формат не поддержан: {shown}")
    target = Path(output_path)
    source_abs = os.path.abspath(str(project_path))
    target_abs = os.path.abspath(str(target))
    if is_within(target_abs, os.path.dirname(source_abs)):
        raise RuntimeError(
            "Ошибка экспорта БД: целевой файл находится внутри каталога "
            "исходного проекта; запись в исходное дерево запрещена, "
            "укажите путь вне каталога проекта")
    if target.exists():
        raise RuntimeError(
            "Ошибка экспорта БД: целевой файл уже существует, "
            "перезапись не запрошена")
    pack_member_index: Optional[int] = None
    if suffix == ".pak":
        pack_member_index = _select_pack_member(str(project_path))
    if config is None:
        headless_config = HeadlessConfig(
            mmain_path=mmain_path,
            process_factory=process_factory,
            owner_kind="cli",
        )
    else:
        headless_config = replace(
            config,
            mmain_path=(
                mmain_path if mmain_path is not None
                else config.mmain_path),
            process_factory=(
                process_factory if process_factory is not None
                else config.process_factory),
        )
    executor = HeadlessExecutor(headless_config)
    before_ns = time.time_ns()
    try:
        result = executor.run(ExportSignalDbRequest(
            source_path=os.path.abspath(str(project_path)),
            output_path=str(target),
            pack_member_index=pack_member_index,
            publish=True,
            overwrite=False,
        ))
    except (HeadlessError, OSError) as exc:
        raise RuntimeError(f"Ошибка экспорта БД: {exc}") from exc
    if not result.verified or (
            result.publication_status is not PublicationStatus.PUBLISHED):
        detail = result.error or "; ".join(result.warnings) or (
            result.process_status.value)
        raise RuntimeError(f"Ошибка экспорта БД: {detail}")
    try:
        try:
            stat = target.stat()
        except OSError as exc:
            raise RuntimeError(
                f"Ошибка экспорта БД: артефакт не найден: "
                f"{type(exc).__name__}") from exc
        if not target.is_file() or stat.st_size <= 0:
            raise RuntimeError(
                "Ошибка экспорта БД: артефакт отсутствует или пуст")
        if stat.st_mtime_ns < before_ns:
            raise RuntimeError(
                "Ошибка экспорта БД: артефакт устаревший "
                "(записан до запуска)")
        try:
            _validate_sdb_artifact(target)
        except Exception as exc:                               # noqa: BLE001
            raise RuntimeError(f"Ошибка экспорта БД: {exc}") from exc
    except Exception as exc:
        cleanup_error = _remove_just_published(target)
        message = str(exc)
        if cleanup_error:
            message += (
                "; не удалось удалить неподтверждённый файл: "
                f"{cleanup_error}")
        if message == str(exc):
            raise
        raise RuntimeError(message) from exc
    return output_path
