"""Тела трёх операций языкового слоя — чистые строки без COM."""

import ast
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from simintech_api.model_operations import (  # noqa: E402
    build_export_model_text_body,
    build_import_model_text_body,
    build_inject_submodel_script_body,
    to_language_literal,
)


def test_literal_escapes_quotes_and_newlines_the_measured_way():
    """Кавычка — через chr(34), перевод строки — через CLRF.

    Измерено 2026-09-29: удвоение `""` в этой сборке даёт пустую строку, а
    обратный слэш не экранирует; рабочая форма — chr(34). Переводы строк
    задаются константой CLRF.

    Обе кавычки текста восстанавливаются **поровну**: в ожидании плана
    `chr(34)` стоял один раз, и текст `type = "Усилитель"` вернулся бы без
    закрывающей кавычки — то есть сломанным. Разбор по кавычке нечётной
    кратности ловится этим ожиданием.
    """
    literal = to_language_literal('type = "Усилитель"\nконец')

    assert literal == (
        '"type = " + chr(34) + "Усилитель" + chr(34) + CLRF + "конец"')


def test_export_body_names_the_artifact_path():
    body = build_export_model_text_body("C:/out/model.txt")
    assert body == 'savemodeltofile(getcurrentprojectid, "C:/out/model.txt");'


def test_import_body_declares_model_as_const_and_calls_createmodel():
    body = build_import_model_text_body('block0: (type = "Ступенька")')

    assert body.startswith("const model : (")
    assert "createmodel(getcurrentprojectid, model);" in body


def test_import_body_does_not_wrap_text_that_is_already_wrapped():
    """Выгрузка приходит со своей скобкой — вторая не добавляется.

    Замер 2026-09-29: текст из `savemodeltofile` — это `( … )` целиком, и
    двойная обёртка (`const model : ( ( … ) );`) не компилируется, причём среда
    об этом молчит: собирался только текст без внешней скобки.
    """
    body = build_import_model_text_body('(\n  block0: (type = "Ступенька")\n)')

    assert body.startswith("const model : (")
    assert "( (" not in body, "текст обёрнут второй раз"
    assert "createmodel(getcurrentprojectid, model);" in body


def test_inject_body_creates_submodel_assigns_script_and_reinits():
    """Рецепт измерен 2026-09-29: без reinitsubmodel скрипт не компилируется."""
    body = build_inject_submodel_script_body(
        'inj_result = createfile("C:/out/data.txt", -1);', submodel_code=102)

    assert "createprimitiv(102," in body
    assert 'setprop(objid, "script",' in body
    assert body.index("reinitsubmodel(objid);") > body.index('setprop(objid, "script"')


def test_import_body_does_not_reinit_lang_blocks():
    """Импорт НЕ пересобирает пины PL-блоков — почему это решение.

    `createmodel` пины не генерирует (замер 01.10.2026), но автоматическая
    пересборка отвергнута: она измеренно неполна для объявлений с размером
    (`a[3]: array` даёт два входа вместо трёх — замер 02.10.2026), а цикл
    затронул бы и уже настроенные блоки: потеря пина у существующего блока
    молча остановила бы расчёт всей модели. Свежие PL-блоки доводятся
    осознанно (`set_block_script` в сервере / `reinitlangblock`).
    """
    body = build_import_model_text_body('block0: (type = "Ступенька")')

    assert "reinitlangblock" not in body


def test_export_body_accepts_explicit_project_context():
    """Явный project_id заменяет getcurrentprojectid без смены формата."""
    body = build_export_model_text_body(
        r"C:\out\model.txt", project_id=42)

    assert body == 'savemodeltofile(42, "C:/out/model.txt");'
    assert "getcurrentprojectid" not in body


def test_import_body_accepts_explicit_project_context():
    body = build_import_model_text_body(
        'block0: (type = "Ступенька")', project_id=42)

    assert "createmodel(42, model);" in body
    assert "getcurrentprojectid" not in body


def test_inject_body_accepts_explicit_container_context():
    """Третий аргумент createprimitiv - явный контейнер из справки языка."""
    body = build_inject_submodel_script_body(
        "x = 1;", submodel_code=102, container_id=77)

    assert "createprimitiv(102," in body
    assert "], 77);" in body
    assert "getcurrentcontainer" not in body


@pytest.mark.parametrize("bad", [0, -1, True, "42", 1.5])
def test_generators_reject_invalid_context_ids(bad):
    """Контекстный идентификатор обязан быть положительным целым."""
    with pytest.raises(ValueError):
        build_export_model_text_body("out.txt", project_id=bad)
    with pytest.raises(ValueError):
        build_import_model_text_body("block0: (type = \"K\")", project_id=bad)
    with pytest.raises(ValueError):
        build_inject_submodel_script_body("x = 1;", container_id=bad)


@pytest.mark.parametrize("bad_path", [
    r'C:\out\bad"name.txt',
    "C:/out/bad\nname.txt",
    "C:/out/bad\rname.txt",
])
def test_export_body_rejects_unsafe_path_characters(bad_path):
    with pytest.raises(ValueError):
        build_export_model_text_body(bad_path)


def test_pure_modules_do_not_pull_com_or_core():
    """model_operations, script_probe и topology остаются чистыми от COM."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    names = [
        os.path.join(root, "simintech_api", "model_operations.py"),
        os.path.join(root, "simintech_api", "script_probe.py"),
        os.path.join(root, "simintech_api", "topology.py"),
    ]
    forbidden = ("comtypes", "fastmcp", "mcp", "simintech_mcp")
    for path in names:
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = (["." * node.level + (node.module or "")]
                           + [f"{'.' * node.level}{node.module or ''}."
                              f"{alias.name}" for alias in node.names])
            else:
                continue
            for module in modules:
                top = module.split(".")[0]
                assert top not in forbidden, (path, module)
                assert "core" not in module, (path, module)
                assert "com_client" not in module, (path, module)
                assert "COMClient" not in module, (path, module)
