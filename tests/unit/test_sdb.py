"""Тесты разбора базы сигналов SimInTech (без COM)."""

import hashlib
import io
import json
import os
import sys
import textwrap
import time
import zlib
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest  # noqa: E402

from simintech_api.headless import (  # noqa: E402
    ExecutionLimits,
    HeadlessConfig,
    WorkspacePolicy,
)
from simintech_api.headless import profile as profile_mod  # noqa: E402
from simintech_api.sdb import (  # noqa: E402
    SignalDatabase,
    export_db_via_macro,
)

# Реальный формат выгрузки: значения обёрнуты в бэктики
SDB_XML = textwrap.dedent("""\
    <?xml version="1.0" encoding="utf-8"?>
    <root>
      <database>
        <category>
          <name>`Управление`</name>
          <nametemplate>`%s`</nametemplate>
          <group>
            <name>`Регулятор`</name>
            <signals>
              <data>
                <name>`Kp`</name>
                <caption>`Пропорциональный коэффициент`</caption>
                <type>`0`</type>
                <mode>`1`</mode>
                <value>`1.5`</value>
              </data>
              <data>
                <name>`Ki`</name>
                <caption>`Интегральный коэффициент`</caption>
                <type>`0`</type>
                <mode>`1`</mode>
                <value>`0.5`</value>
              </data>
            </signals>
          </group>
        </category>
      </database>
    </root>
""")


# Та же структура, но значения в одинарных кавычках: так выглядят поставляемые
# каталоги оборудования. Раньше такой файл не разбирался вовсе - `int('0')`
# получал строку вместе с кавычками и падал.
SDB_XML_SINGLE_QUOTES = textwrap.dedent("""\
    <?xml version="1.0" encoding="utf-8"?>
    <root>
      <database>
        <category>
          <name>'Оборудование'</name>
          <nametemplate>'%s'</nametemplate>
          <group>
            <name>'Насос'</name>
            <signals>
              <data>
                <name>'wn'</name>
                <caption>'Номинальная скорость'</caption>
                <type>'0'</type>
                <mode>'1'</mode>
                <value>'3000'</value>
              </data>
            </signals>
          </group>
        </category>
      </database>
    </root>
""")


def _write(tmp_path):
    path = tmp_path / "signals.xml"
    path.write_text(SDB_XML, encoding="utf-8")
    return path


# Структура снята с поставляемого каталога `bin/DataBase/Catalog/pumps.xml`:
# шаблон лежит в категории, рядом с `<nametemplate>`, и группа повторяет его
# имена и значения.
SDB_XML_WITH_TEMPLATE = textwrap.dedent("""\
    <?xml version="1.0" encoding="utf-8"?>
    <Header>
    <database>
     <category>
      <name>'HS - Насос'</name>
      <nametemplate></nametemplate>
      <signalstemplate>
       <data>
        <name>'wn'</name>
        <caption>'Номинальная частота'</caption>
        <type>'0'</type>
        <mode>'1'</mode>
        <value>'12.3333333333333'</value>
        <textvalue>'740/60'</textvalue>
        <fconstant>'1'</fconstant>
        <script></script>
       </data>
       <data>
        <name>'Qnom'</name>
        <caption>'Номинальный расход'</caption>
        <type>'0'</type>
        <mode>'1'</mode>
        <value>'1000'</value>
        <textvalue></textvalue>
        <fconstant>'1'</fconstant>
        <script></script>
       </data>
      </signalstemplate>
      <group>
       <name>'Насос1'</name>
       <signals>
        <data>
         <name>'wn'</name>
         <caption>'Номинальная частота'</caption>
         <type>'0'</type>
         <mode>'1'</mode>
         <value>'12.3333333333333'</value>
        </data>
        <data>
         <name>'Qnom'</name>
         <caption>'Номинальный расход'</caption>
         <type>'0'</type>
         <mode>'1'</mode>
         <value>'1000'</value>
        </data>
       </signals>
      </group>
     </category>
    </database>
    </Header>
""")


def test_from_xml_loads_categories_and_signals(tmp_path):
    db = SignalDatabase.from_xml(_write(tmp_path))

    assert db.is_loaded is True
    assert [c["name"] for c in db.list_categories()] == ["Управление"]


def test_full_signal_name_is_group_underscore_name(tmp_path):
    """Полное имя сигнала - <группа>_<сигнал>, как его адресует SimInTech."""
    info = SignalDatabase.from_xml(_write(tmp_path)).get_signal_info("Регулятор_Kp")

    assert info is not None
    assert info["name"] == "Kp"
    assert info["group"] == "Регулятор"


def test_find_signal_by_pattern(tmp_path):
    found = SignalDatabase.from_xml(_write(tmp_path)).find_signal("K*")

    assert sorted(f["name"] for f in found) == ["Ki", "Kp"]


def test_signals_are_indexed_by_composite_key(tmp_path):
    """Составной ключ <категория>.<группа>.<имя> тоже в индексе."""
    info = SignalDatabase.from_xml(_write(tmp_path)).get_signal_info(
        "Управление.Регулятор.Kp")

    assert info is not None
    assert info["name"] == "Kp"


def test_signal_template_is_not_a_signal(tmp_path):
    """`<signalstemplate>` - прототип категории, а не её сигналы.

    В поставке каждый сигнал группы повторяет шаблон (то же имя, то же
    значение), поэтому разбор шаблона как сигналов удвоил бы счёт и добавил бы
    записи, которых в базе нет.
    """
    path = tmp_path / "signals.xml"
    path.write_text(SDB_XML_WITH_TEMPLATE, encoding="utf-8")

    db = SignalDatabase.from_xml(path)

    # В группе два сигнала; шаблон описывает те же два и в счёт не идёт.
    assert [c["signal_count"] for c in db.list_categories()] == [2]
    assert [c["template_signal_count"] for c in db.list_categories()] == [2]
    assert len(db.list_signals()) == 2
    assert [s["name"] for s in db.find_signal("*")] == ["wn", "Qnom"]


def test_category_template_exposes_prototype(tmp_path):
    """Шаблон доступен отдельно - с именами, значениями и типом."""
    path = tmp_path / "signals.xml"
    path.write_text(SDB_XML_WITH_TEMPLATE, encoding="utf-8")

    db = SignalDatabase.from_xml(path)

    assert db.category_template("HS - Насос") == [
        {"name": "wn", "caption": "Номинальная частота", "type": 0, "mode": 1,
         "value": "12.3333333333333"},
        {"name": "Qnom", "caption": "Номинальный расход", "type": 0, "mode": 1,
         "value": "1000"},
    ]
    assert db.category_template("Нет такой") == []


def test_category_without_template_parses(tmp_path):
    """Отсутствие `<signalstemplate>` - обычное состояние, а не ошибка."""
    db = SignalDatabase.from_xml(_write(tmp_path))

    assert [c["template_signal_count"] for c in db.list_categories()] == [0]
    assert db.category_template("Управление") == []


#: Каталоги оборудования поставки - по ним проверяется разбор на настоящих
#: файлах. Рукописная фикстура один раз уже скрыла падение `sdb.py`, поэтому
#: счёт сверяется там, где поставка есть. Каталог можно задать переменной
#: `SIMINTECH_BIN`; без него проверка пропускается (в CI поставки нет).
CATALOG_DIR = os.path.join(
    os.environ.get("SIMINTECH_BIN", "/mnt/c/SimInTech64/bin"),
    "DataBase", "Catalog")


@pytest.mark.parametrize("name, groups, signals, template", [
    ("pumps.xml", 3, 54, 18),
    ("valves.xml", 3, 15, 5),
])
def test_real_distribution_catalog(name, groups, signals, template):
    """Числа этих файлов посчитаны по байтам поставки, а не по документации."""
    path = os.path.join(CATALOG_DIR, name)
    if not os.path.exists(path):
        pytest.skip(f"поставки нет: {path}")

    db = SignalDatabase.from_xml(path)
    cats = db.list_categories()

    assert len(cats) == 1
    assert cats[0]["group_count"] == groups
    assert cats[0]["signal_count"] == signals
    assert cats[0]["template_signal_count"] == template
    # Ни одно имя шаблона не теряется: все они есть среди сигналов групп.
    names = {s["name"] for s in db.list_signals()}
    assert {s["name"] for s in db.category_template(cats[0]["name"])} <= names


def test_single_quotes_are_stripped(tmp_path):
    """Файл с одинарными кавычками разбирается, а не падает на `int('0')`.

    Такая конвенция есть в поставляемых каталогах оборудования; раньше разбор
    останавливался на первом же сигнале, и вместо базы получалось исключение.
    """
    path = tmp_path / "signals.xml"
    path.write_text(SDB_XML_SINGLE_QUOTES, encoding="utf-8")

    info = SignalDatabase.from_xml(path).get_signal_info("Насос_wn")

    assert info is not None
    assert info["name"] == "wn"
    assert info["caption"] == "Номинальная скорость"
    assert info["type"] == 0


def test_non_numeric_type_does_not_break_parsing(tmp_path):
    """Мусор в служебном поле не роняет разбор целого файла."""
    path = tmp_path / "signals.xml"
    path.write_text(SDB_XML.replace("<type>`0`</type>", "<type>`n/a`</type>"),
                    encoding="utf-8")

    info = SignalDatabase.from_xml(path).get_signal_info("Регулятор_Kp")

    assert info is not None
    assert info["type"] == 0


# ─── Защита от XXE ────────────────────────────────────────────────

# «Мяч» из сущностей: без защиты разворачивается в гигабайты
BILLION_LAUGHS = """<?xml version="1.0"?>
<!DOCTYPE lolz [
  <!ENTITY lol "lol">
  <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
  <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
]>
<root>
  <database>
    <category>
      <name>&lol3;</name>
      <group><name>`G`</name><signals/></group>
    </category>
  </database>
</root>
"""

# Классический XXE: попытка прочитать локальный файл через сущность
XXE_FILE_READ = """<?xml version="1.0"?>
<!DOCTYPE foo [
  <!ENTITY xxe SYSTEM "file:///etc/passwd">
]>
<root><database><category><name>&xxe;</name></category></database></root>
"""


def test_dtd_is_rejected(tmp_path):
    """Документ с DOCTYPE не должен разбираться: это вектор XXE."""
    path = tmp_path / "evil.xml"
    path.write_text(BILLION_LAUGHS, encoding="utf-8")

    with pytest.raises(Exception):
        SignalDatabase.from_xml(path)


def test_external_entity_is_rejected(tmp_path):
    """Внешняя сущность (чтение файла) не должна раскрываться."""
    path = tmp_path / "xxe.xml"
    path.write_text(XXE_FILE_READ, encoding="utf-8")

    with pytest.raises(Exception):
        SignalDatabase.from_xml(path)


def test_normal_document_still_parses(tmp_path):
    """Защита не ломает обычные выгрузки SimInTech - в них нет DOCTYPE."""
    db = SignalDatabase.from_xml(_write(tmp_path))

    assert db.is_loaded is True


# ─── Экспорт БД через headless-исполнитель ───────────────────────


def _binary_prt() -> bytes:
    """Минимальный двоичный .prt (zlib-поток с шапкой и XML проекта)."""
    header = bytearray(135)
    header[0:4] = (135).to_bytes(4, "little")
    header[5] = 0
    header[6:8] = b"\x01\x01"
    header[8] = 1
    return zlib.compress(
        bytes(header) + b"<Header><project><page/></project></Header>", 9)


class FakeBackend:
    def __init__(self):
        self.is_supported = True
        self.holder = None
        self.next_handle = 100

    def supported(self):
        return self.is_supported

    def create(self, name):
        handle = self.next_handle
        self.next_handle += 1
        return handle

    def wait(self, handle, timeout_ms):
        if self.holder is not None:
            return profile_mod.WAIT_TIMEOUT
        self.holder = handle
        return profile_mod.WAIT_OBJECT_0

    def release(self, handle):
        if self.holder == handle:
            self.holder = None
        return True

    def close(self, handle):
        return None


class FakeProcess:
    def __init__(self, returncode=0):
        self.pid = 4242
        self.native_handle = 901
        self.stdout = io.BytesIO(b"")
        self.stderr = io.BytesIO(b"")
        self.returncode = returncode
        self.closed = False

    def poll(self):
        return self.returncode

    def finish(self, code):
        self.returncode = int(code)

    def terminate_suspended(self):
        self.returncode = 1

    def close(self):
        self.closed = True
        for stream in (self.stdout, self.stderr):
            try:
                stream.close()
            except Exception:
                pass


class FakeFactory:
    def __init__(self, process=None, *, on_spawn=None):
        self.process = process if process is not None else FakeProcess()
        self.on_spawn = on_spawn
        self.calls = []

    def spawn(self, request, *, suspended):
        self.calls.append(request)
        if self.on_spawn is not None:
            self.on_spawn(request)
        return self.process


@pytest.fixture(autouse=True)
def _reset_profile(monkeypatch):
    monkeypatch.setattr(profile_mod, "_process_owner", None)
    yield
    monkeypatch.setattr(profile_mod, "_process_owner", None)


def _config(tmp_path, factory):
    policy = WorkspacePolicy(txn_root=str(tmp_path / "txn"))
    limits = ExecutionLimits(
        timeout_s=5.0, terminate_grace_s=0.05, poll_interval_s=0.001,
        artifact_read_timeout_s=0.2, artifact_poll_interval_s=0.001)
    return HeadlessConfig(
        mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "artifacts"),
        journal_root=str(tmp_path / "journal"),
        workspace_policy=policy,
        limits=limits,
        env={"BASE": "1"},
        platform="linux",
        process_factory=factory,
        identity_provider=lambda pid: (1000.0, "mmain.exe"),
        group_kill=lambda pgid, sig: None,
        group_alive=lambda pgid: False,
        mutex_backend=FakeBackend(),
        profile_owner_file=str(tmp_path / "owner"),
        profile_state_file=str(tmp_path / "state.json"),
        clock=time.monotonic,
        sleep=time.sleep,
        wall_clock=time.time,
    )


def _read_macro(request):
    argv = list(request.argv)
    macro_path = argv[argv.index("/macros") + 1]
    raw = Path(macro_path).read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1251")
    return macro_path, text


def _write_macro_results(request, *, xml_text=SDB_XML, write_output=True,
                         write_marker=True):
    """Сымитировать типизированный макрос db_export по его манифесту."""
    macro_path, macro_text = _read_macro(request)
    workspace_root = os.path.dirname(macro_path)
    meta_dir = os.path.join(workspace_root, "meta")
    inputs_path = os.path.join(meta_dir, "inputs.json")
    manifest_bytes = Path(inputs_path).read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    out_dir = os.path.join(workspace_root, "out")
    os.makedirs(out_dir, exist_ok=True)
    output_path = os.path.join(out_dir, manifest["output"])
    if write_output:
        Path(output_path).write_text(xml_text, encoding="utf-8")
    if write_marker:
        marker_sha = hashlib.sha256(manifest_bytes).hexdigest()
        marker = os.path.join(meta_dir, "marker.txt")
        Path(marker).write_text(
            f"TOKEN={manifest['token']}\n"
            f"OPID={manifest['opid']}\n"
            "STATUS=ok\n"
            f"PROJECT={manifest['project']}\n"
            f"OUTPUT={manifest['output']}\n"
            f"MANIFEST={inputs_path}\n"
            f"SHA256={marker_sha}\n"
            f"INPUTS_SHA256={marker_sha}\n"
            "END_MARKER\n",
            encoding="utf-8")
    return macro_text, output_path


def _make_project(tmp_path, name="model.prt"):
    src = tmp_path / "src"
    src.mkdir(parents=True, exist_ok=True)
    path = src / name
    path.write_bytes(_binary_prt())
    return path


def _make_pack(tmp_path, members, active="0=1"):
    src = tmp_path / "src"
    src.mkdir(parents=True, exist_ok=True)
    files = []
    for index, member in enumerate(members):
        member_path = src / member
        member_path.parent.mkdir(parents=True, exist_ok=True)
        member_path.write_bytes(_binary_prt())
        files.append(f"{index}={member}")
    pak = src / "pack.pak"
    pak.write_text(
        "[Form]\nRect.L=0\n"
        "[Common]\nRelativePath=1\n"
        f"[Files]\nCount={len(members)}\n" + "\n".join(files) + "\n"
        f"[Active]\n{active}\n"
        "[TimeSync]\n0=1\n",
        encoding="utf-8-sig")
    return pak


def test_export_db_prt_uses_isolated_copy_and_validates_xml(tmp_path):
    source = _make_project(tmp_path)
    original = source.read_bytes()
    seen = {}
    factory = FakeFactory(on_spawn=lambda req: seen.update(
        macro=_write_macro_results(req)[0]))
    out = tmp_path / "out" / "signals.xml"

    result = export_db_via_macro(
        str(source), str(out), config=_config(tmp_path, factory))

    assert result == str(out)
    assert out.is_file()
    assert SignalDatabase.from_xml(out).get_signal_info(
        "Регулятор_Kp") is not None
    macro = seen["macro"]
    assert "openproject(" in macro
    assert "initproject(" in macro
    assert "dbexporttoxml(" in macro
    assert "closeproject(" in macro
    assert "closeapp;" in macro
    assert str(source) not in macro
    assert source.read_bytes() == original
    staged_arg = factory.calls[0].argv[2]
    assert os.path.abspath(staged_arg) != os.path.abspath(str(source))


def test_export_db_pak_selects_member_and_guards_closepack(tmp_path):
    pack = _make_pack(tmp_path, ["one.prt"])
    seen = {}
    factory = FakeFactory(on_spawn=lambda req: seen.update(
        macro=_write_macro_results(req)[0]))
    out = tmp_path / "out" / "signals.xml"

    result = export_db_via_macro(
        str(pack), str(out), config=_config(tmp_path, factory))

    assert result == str(out)
    macro = seen["macro"]
    assert "openpack(" in macro
    assert "initpack(" in macro
    assert "getpackprojectid(hl_pack, 0)" in macro
    assert "dbexporttoxml(" in macro
    assert "closepack(hl_pack, 0)" in macro
    assert "closeproject(" in macro
    assert "if hl_pack <> 0 then begin" in macro
    assert macro.index("if hl_pack <> 0 then begin") < macro.index(
        "closepack(hl_pack, 0)")
    assert "closepack(-1" not in macro
    assert str(pack) not in macro


def test_export_db_pak_prefers_active_member(tmp_path):
    src = tmp_path / "src"
    src.mkdir(parents=True)
    (src / "inactive.prt").write_bytes(_binary_prt())
    (src / "active.prt").write_bytes(_binary_prt())
    pak = src / "pack.pak"
    pak.write_text(
        "[Form]\nRect.L=0\n[Common]\nRelativePath=1\n"
        "[Files]\nCount=2\n0=inactive.prt\n1=active.prt\n"
        "[Active]\n0=0\n1=1\n[TimeSync]\n0=1\n1=1\n",
        encoding="utf-8-sig")
    seen = {}
    factory = FakeFactory(on_spawn=lambda req: seen.update(
        macro=_write_macro_results(req)[0]))
    out = tmp_path / "out" / "signals.xml"

    export_db_via_macro(str(pak), str(out), config=_config(tmp_path, factory))

    assert "getpackprojectid(hl_pack, 1)" in seen["macro"]


def test_export_db_pak_without_members_refuses_before_spawn(tmp_path):
    src = tmp_path / "src"
    src.mkdir(parents=True)
    pak = src / "empty.pak"
    pak.write_text(
        "[Form]\nRect.L=0\n[Common]\nRelativePath=1\n"
        "[Files]\nCount=0\n[Active]\n[TimeSync]\n",
        encoding="utf-8-sig")
    factory = FakeFactory()

    with pytest.raises(RuntimeError, match="нет проектов|участник"):
        export_db_via_macro(
            str(pak), str(tmp_path / "out.xml"),
            config=_config(tmp_path, factory))
    assert factory.calls == []


def test_export_db_pak_missing_member_refuses_before_spawn(tmp_path):
    src = tmp_path / "src"
    src.mkdir(parents=True)
    pak = src / "missing.pak"
    pak.write_text(
        "[Form]\nRect.L=0\n[Common]\nRelativePath=1\n"
        "[Files]\nCount=1\n0=absent.prt\n[Active]\n0=1\n"
        "[TimeSync]\n0=1\n",
        encoding="utf-8-sig")
    factory = FakeFactory()

    with pytest.raises(RuntimeError, match="валидного участника"):
        export_db_via_macro(
            str(pak), str(tmp_path / "out.xml"),
            config=_config(tmp_path, factory))
    assert factory.calls == []


@pytest.mark.parametrize("relative_target", ["signals.xml", "nested/signals.xml"])
def test_export_db_refuses_target_inside_source_tree(tmp_path, relative_target):
    source = _make_project(tmp_path)
    out = source.parent / relative_target
    factory = FakeFactory()

    with pytest.raises(RuntimeError, match="исходн"):
        export_db_via_macro(
            str(source), str(out), config=_config(tmp_path, factory))
    assert factory.calls == []
    assert not out.exists()


@pytest.mark.parametrize("xml_text", [
    "<foo/>",
    "<Header><database/></Header>",
    "<root><database><notcategory/></database></root>",
    "<other><database><category><name>`X`</name></category></database></other>",
])
def test_export_db_rejects_wellformed_non_sdb_xml_without_publish(
        tmp_path, xml_text):
    source = _make_project(tmp_path)
    out = tmp_path / "out" / "signals.xml"

    def on_spawn(request, payload=xml_text):
        _write_macro_results(request, xml_text=payload)

    factory = FakeFactory(on_spawn=on_spawn)
    with pytest.raises(RuntimeError, match="XML|database|категор"):
        export_db_via_macro(
            str(source), str(out), config=_config(tmp_path, factory))
    assert not out.exists()


def test_export_db_refuses_existing_stale_target(tmp_path):
    source = _make_project(tmp_path)
    out = tmp_path / "out" / "signals.xml"
    out.parent.mkdir(parents=True)
    out.write_text("<old/>", encoding="utf-8")
    factory = FakeFactory()

    with pytest.raises(RuntimeError, match="уже существует"):
        export_db_via_macro(
            str(source), str(out), config=_config(tmp_path, factory))
    assert factory.calls == []
    assert out.read_text(encoding="utf-8") == "<old/>"


def test_export_db_rejects_corrupt_xml_without_returning_path(tmp_path):
    source = _make_project(tmp_path)
    factory = FakeFactory(on_spawn=lambda req: _write_macro_results(
        req, xml_text="<database><broken"))
    out = tmp_path / "out" / "signals.xml"

    with pytest.raises(RuntimeError):
        export_db_via_macro(
            str(source), str(out), config=_config(tmp_path, factory))
    assert not out.exists()


def test_export_db_rejects_empty_or_missing_output(tmp_path):
    source = _make_project(tmp_path)
    out = tmp_path / "out" / "signals.xml"
    factory = FakeFactory(on_spawn=lambda req: _write_macro_results(
        req, xml_text=""))
    with pytest.raises(RuntimeError):
        export_db_via_macro(
            str(source), str(out), config=_config(tmp_path, factory))
    assert not out.exists()

    factory2 = FakeFactory(on_spawn=lambda req: _write_macro_results(
        req, write_output=False))
    out2 = tmp_path / "out2" / "signals.xml"
    with pytest.raises(RuntimeError):
        export_db_via_macro(
            str(source), str(out2), config=_config(tmp_path / "r2", factory2))
    assert not out2.exists()


def test_export_db_rejects_stale_output_from_macro(tmp_path):
    source = _make_project(tmp_path)

    def stale(request):
        _macro, output_path = _write_macro_results(request)
        old = time.time_ns() - 10_000_000_000
        os.utime(output_path, ns=(old, old))

    factory = FakeFactory(on_spawn=stale)
    out = tmp_path / "out" / "signals.xml"

    with pytest.raises(RuntimeError):
        export_db_via_macro(
            str(source), str(out), config=_config(tmp_path, factory))
    assert not out.exists()


def test_export_db_reports_process_failure(tmp_path):
    source = _make_project(tmp_path)
    factory = FakeFactory(
        FakeProcess(returncode=1),
        on_spawn=lambda req: _write_macro_results(req))
    out = tmp_path / "out" / "signals.xml"

    with pytest.raises(RuntimeError):
        export_db_via_macro(
            str(source), str(out), config=_config(tmp_path, factory))
    assert not out.exists()


def test_export_db_missing_source_is_runtime_error(tmp_path):
    factory = FakeFactory()
    with pytest.raises(RuntimeError, match="не найден"):
        export_db_via_macro(
            str(tmp_path / "absent.prt"), str(tmp_path / "db.xml"),
            config=_config(tmp_path, factory))
    assert factory.calls == []


def test_sdb_namespace_xml_keeps_categories_and_export_validates(tmp_path):
    namespaced = SDB_XML.replace(
        "<root>", '<root xmlns="urn:simintech:sdb">')
    direct = tmp_path / "namespaced.xml"
    direct.write_text(namespaced, encoding="utf-8")
    parsed = SignalDatabase.from_xml(direct)
    assert parsed.is_loaded is True
    assert [item.name for item in parsed.categories] == ["Управление"]
    assert len(parsed.categories[0].groups) == 1
    assert len(parsed.categories[0].groups[0].signals) == 2

    source = _make_project(tmp_path)
    out = tmp_path / "out" / "signals.xml"
    factory = FakeFactory(
        on_spawn=lambda request: _write_macro_results(
            request, xml_text=namespaced))
    result = export_db_via_macro(
        str(source), str(out), config=_config(tmp_path, factory))
    assert out.is_file()
    assert "Управление" in Path(result).read_text(encoding="utf-8")
