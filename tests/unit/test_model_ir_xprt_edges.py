"""Model IR: отказы, пределы, дубли имен, память и границы субмоделей."""

import hashlib
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from simintech_api.model_ir import (  # noqa: E402
    Limits,
    ModelIRLimitError,
    ObjectKind,
    WireEndKind,
    XprtParseError,
    parse_xprt,
    parse_xprt_file,
)

MINIMAL = """<Header><project><page>
  <object>
    <name>`K`</name><class_name>`Константа`</class_name><obj_type>`100`</obj_type>
  </object>
</page></project></Header>"""

TWO_OBJECTS = """<Header><project><page>
  <object>
    <name>`A`</name>
    <class_name>`Ступенька`</class_name>
    <obj_type>`100`</obj_type></object>
  <object>
    <name>`B`</name>
    <class_name>`Усилитель`</class_name>
    <obj_type>`100`</obj_type></object>
</page></project></Header>"""

DUPLICATES = """<Header><project><page>
  <object><name>`X`</name><class_name>`Ступенька`</class_name><obj_type>`100`</obj_type></object>
  <object><name>`X`</name><class_name>`Усилитель`</class_name><obj_type>`100`</obj_type></object>
  <object><name>`W`</name>
    <class_name>`Математическая связь`</class_name>
    <obj_type>`101`</obj_type>
    <start_bl_index>`-1`</start_bl_index><end_bl_index>`-1`</end_bl_index>
  </object>
  <object><name>`W`</name>
    <class_name>`Математическая связь`</class_name>
    <obj_type>`101`</obj_type>
    <start_bl_index>`-1`</start_bl_index><end_bl_index>`-1`</end_bl_index>
  </object>
</page></project></Header>"""

UNKNOWN = """<Header><project><page>
  <object><name>`U`</name><class_name>`Неизвестный`</class_name><obj_type>`999`</obj_type></object>
</page></project></Header>"""

MEMORY = """<Header><project><page>
  <object>
    <name>`To`</name><class_name>`В память`</class_name><obj_type>`104`</obj_type>
    <ports><port><name>`u`</name><mode>`0`</mode></port></ports>
    <visual_props><data><name>`PortNames`</name><value>`VAR`</value></data></visual_props>
  </object>
  <object>
    <name>`From`</name><class_name>`Из памяти`</class_name><obj_type>`105`</obj_type>
    <ports><port><name>`y`</name><mode>`1`</mode></port></ports>
    <visual_props><data><name>`PortNames`</name><value>`VAR`</value></data></visual_props>
  </object>
  <object>
    <name>`To2`</name><class_name>`В память`</class_name><obj_type>`104`</obj_type>
    <ports><port><name>`u`</name><mode>`0`</mode></port></ports>
    <visual_props><data><name>`PortNames`</name><value>`OTHER`</value></data></visual_props>
  </object>
  <object>
    <name>`To3`</name><class_name>`В память`</class_name><obj_type>`104`</obj_type>
    <ports><port><name>`u`</name><mode>`0`</mode></port></ports>
  </object>
</page></project></Header>"""

BOUNDARY_UNRESOLVED = """<Header><project><page>
  <object>
    <name>`S`</name><class_name>`Субмодель`</class_name><obj_type>`102`</obj_type>
    <ports><port><name>`x`</name><mode>`0`</mode></port></ports>
    <page><name></name></page>
  </object>
</page></project></Header>"""

DEEP = """<Header><project><page>
  <object>
    <name>`S`</name><class_name>`Субмодель`</class_name><obj_type>`102`</obj_type>
    <page><name></name>
      <object><name>`K`</name><class_name>`Усилитель`</class_name><obj_type>`100`</obj_type></object>
    </page>
  </object>
</page></project></Header>"""


def test_broken_xml_is_refusal_not_empty_model():
    with pytest.raises(XprtParseError):
        parse_xprt("<Header><project><page>")


def test_object_limit_is_refusal():
    with pytest.raises(ModelIRLimitError):
        parse_xprt(TWO_OBJECTS, limits=Limits(max_objects=1))


def test_byte_limit_is_refusal():
    with pytest.raises(ModelIRLimitError):
        parse_xprt(MINIMAL, limits=Limits(max_bytes=10))


def test_depth_limit_is_refusal():
    with pytest.raises(ModelIRLimitError):
        parse_xprt(DEEP, limits=Limits(max_depth=1))


def test_duplicate_names_get_distinct_addresses_and_info():
    ir = parse_xprt(DUPLICATES)
    addresses = [item.address for item in ir.objects] + [
        item.address for item in ir.wires]
    assert len(addresses) == 4
    assert len(set(addresses)) == 4
    assert "main::X#0" in addresses
    assert "main::X#1" in addresses
    assert ir.coverage.discrepancy_counts["duplicate_object_name"] == 1
    assert ir.coverage.discrepancy_counts["duplicate_wire_name"] == 1


def test_unknown_object_type_is_kept_and_counted():
    ir = parse_xprt(UNKNOWN)
    obj = ir.object_by_address("main::U")
    assert obj is not None
    assert obj.kind is ObjectKind.UNKNOWN
    assert ir.coverage.unknown_object_types == 1
    assert ir.coverage.discrepancy_counts["unknown_object_type"] == 1


def test_memory_links_pair_by_portnames():
    ir = parse_xprt(MEMORY)
    by_variable = {item.variable: item for item in ir.memory_links}
    assert by_variable["VAR"].resolved is True
    assert by_variable["VAR"].writers == ("main::To:0",)
    assert by_variable["VAR"].readers == ("main::From:0",)
    assert by_variable["OTHER"].resolved is False
    assert by_variable["OTHER"].reason == "unpaired"
    assert "" in by_variable
    assert by_variable[""].reason == "memory_name_missing"
    assert ir.coverage.discrepancy_counts["memory_unpaired"] == 1
    assert ir.coverage.discrepancy_counts["memory_name_missing"] == 1


def test_boundary_without_internal_port_is_unresolved():
    ir = parse_xprt(BOUNDARY_UNRESOLVED)
    assert len(ir.boundaries) == 1
    boundary = ir.boundaries[0]
    assert boundary.resolved is False
    assert boundary.reason == "not_found"
    assert ir.coverage.discrepancy_counts["boundary_unresolved"] == 1


def test_file_parse_matches_text_and_hashes_bytes(tmp_path):
    path = tmp_path / "model.xprt"
    path.write_bytes(MINIMAL.encode("utf-8"))
    from_file = parse_xprt_file(path)
    from_text = parse_xprt(MINIMAL)
    assert from_file.meta.structure_hash == from_text.meta.structure_hash
    assert from_file.meta.content_hash == from_text.meta.content_hash
    assert from_file.meta.source_hashes["xprt"] == hashlib.sha256(
        MINIMAL.encode("utf-8")).hexdigest()


def test_xml_declaration_is_accepted():
    text = '<?xml version="1.0" encoding="utf-8"?>\n' + MINIMAL
    ir = parse_xprt(text)
    assert len(ir.objects) == 1


LEGACY_CONTAINER = """<Header><project><page>
  <object>
    <name>`S`</name><class_name>`Субмодель`</class_name><obj_type>`102`</obj_type>
    <containerblock>
      <object><name>`K`</name><class_name>`Усилитель`</class_name><obj_type>`100`</obj_type></object>
    </containerblock>
  </object>
</page></project></Header>"""

BRANCH_AMBIGUOUS = """<Header><project><page>
  <object>
    <name>`A`</name>
    <class_name>`Ступенька`</class_name>
    <obj_type>`100`</obj_type>
    <ports><port><name>`y`</name><mode>`1`</mode></port></ports>
  </object>
  <object>
    <name>`B`</name>
    <class_name>`Усилитель`</class_name>
    <obj_type>`100`</obj_type>
    <ports>
      <port><name>`u1`</name><mode>`0`</mode></port>
      <port><name>`u2`</name><mode>`0`</mode></port>
    </ports>
  </object>
  <object>
    <name>`P`</name>
    <class_name>`Математическая связь`</class_name>
    <obj_type>`101`</obj_type>
    <start_bl_index>`0`</start_bl_index><start_port_index>`0`</start_port_index>
    <end_bl_index>`1`</end_bl_index><end_port_index>`0`</end_port_index>
  </object>
  <object>
    <name>`P`</name>
    <class_name>`Математическая связь`</class_name>
    <obj_type>`101`</obj_type>
    <start_bl_index>`0`</start_bl_index><start_port_index>`0`</start_port_index>
    <end_bl_index>`1`</end_bl_index><end_port_index>`0`</end_port_index>
  </object>
  <object>
    <name>`BR`</name>
    <class_name>`Математическая связь`</class_name>
    <obj_type>`101`</obj_type>
    <start_bl_index>`-1`</start_bl_index><start_port_index>`-1`</start_port_index>
    <parent_wire_name>`P`</parent_wire_name><parentwirenode>`0`</parentwirenode>
    <end_bl_index>`1`</end_bl_index><end_port_index>`1`</end_port_index>
  </object>
</page></project></Header>"""

MEMORY_NO_PORT = """<Header><project><page>
  <object>
    <name>`To`</name><class_name>`В память`</class_name><obj_type>`104`</obj_type>
    <visual_props><data><name>`PortNames`</name><value>`VAR`</value></data></visual_props>
  </object>
</page></project></Header>"""

WIDTH_MODEL = """<Header><project><page>
  <object>
    <name>`K`</name><class_name>`Константа`</class_name><obj_type>`100`</obj_type>
    <visual_props><data><name>`Width`</name><value>`60`</value></data></visual_props>
  </object>
</page></project></Header>"""


def test_legacy_containerblock_is_counted_not_kept_as_object():
    ir = parse_xprt(LEGACY_CONTAINER)
    assert len(ir.objects) == 1
    assert ir.object_by_address("main::S") is not None
    assert ir.coverage.skipped["legacy_containerblock_objects"] == 1


def test_ambiguous_branch_parent_is_unresolved():
    ir = parse_xprt(BRANCH_AMBIGUOUS)
    branch = next(item for item in ir.wires if item.name == "BR")
    assert branch.start.resolved is False
    assert branch.start.reason == "branch_parent_not_found"
    assert ir.coverage.unresolved_branches == 1
    details = [item.detail for item in ir.discrepancies
               if item.code == "branch_parent_unresolved"]
    assert any("неоднозначен" in item for item in details)


def test_memory_cell_without_port_is_unresolved():
    ir = parse_xprt(MEMORY_NO_PORT)
    link = next(item for item in ir.memory_links if item.variable == "VAR")
    assert link.resolved is False
    assert link.reason == "port_missing"
    assert ir.coverage.discrepancy_counts["memory_port_missing"] == 1


def test_width_does_not_change_content_hash():
    base = parse_xprt(WIDTH_MODEL)
    changed = parse_xprt(WIDTH_MODEL.replace("<value>`60`</value>",
                                             "<value>`100`</value>"))
    assert changed.meta.structure_hash == base.meta.structure_hash
    assert changed.meta.content_hash == base.meta.content_hash


NUMBERED = """<Header><project><page>
  <object_0>
    <name>`A`</name><class_name>`Ступенька`</class_name><obj_type>`100`</obj_type>
    <ports><port><name>`y`</name><mode>`1`</mode></port></ports>
  </object_0>
  <object_1>
    <name>`B`</name><class_name>`Усилитель`</class_name><obj_type>`100`</obj_type>
    <ports><port><name>`u`</name><mode>`0`</mode></port></ports>
  </object_1>
  <object_2>
    <name>`W`</name>
    <class_name>`Математическая связь`</class_name>
    <obj_type>`101`</obj_type>
    <start_bl_index>`0`</start_bl_index><start_port_index>`0`</start_port_index>
    <end_bl_index>`1`</end_bl_index><end_port_index>`0`</end_port_index>
  </object_2>
</page></project></Header>"""

PLAIN_VALUE = """<Header><project><page>
  <object>
    <name>`K`</name><class_name>`Константа`</class_name><obj_type>`100`</obj_type>
    <custom_props>
      <data><name>`a`</name><value>1</value></data>
    </custom_props>
  </object>
</page></project></Header>"""

SCRIPT_HASH = """<Header><project><page>
  <script>`x;`#13#10`y;`</script>
  <object>
    <name>`K`</name><class_name>`Константа`</class_name><obj_type>`100`</obj_type>
    <custom_props>
      <data><name>`Script`</name><value>`a;`#13#10`b;`</value></data>
    </custom_props>
  </object>
</page></project></Header>"""

EXTERNAL_SUBMODEL = """<Header><project><page>
  <object>
    <name>`S`</name><class_name>`Субмодель`</class_name><obj_type>`102`</obj_type>
    <filename>`ext.sub`</filename>
    <ports><port><name>`x`</name><mode>`0`</mode></port></ports>
  </object>
</page></project></Header>"""

DANGLING_START = """<Header><project><page>
  <object><name>`A`</name><class_name>`Ступенька`</class_name><obj_type>`100`</obj_type>
    <ports><port><name>`y`</name><mode>`1`</mode></port></ports>
  </object>
  <object><name>`B`</name><class_name>`Усилитель`</class_name><obj_type>`100`</obj_type>
    <ports><port><name>`u`</name><mode>`0`</mode></port></ports>
  </object>
  <object><name>`W`</name>
    <class_name>`Математическая связь`</class_name>
    <obj_type>`101`</obj_type>
    <start_bl_index>`-1`</start_bl_index><start_port_index>`-1`</start_port_index>
    <end_bl_index>`1`</end_bl_index><end_port_index>`0`</end_port_index>
  </object>
</page></project></Header>"""

WIRE_ERRORS = """<Header><project><page>
  <object><name>`A`</name><class_name>`Ступенька`</class_name><obj_type>`100`</obj_type>
    <ports><port><name>`y`</name><mode>`1`</mode></port></ports>
  </object>
  <object><name>`B`</name><class_name>`Усилитель`</class_name><obj_type>`100`</obj_type>
    <ports><port><name>`u`</name><mode>`0`</mode></port></ports>
  </object>
  <object><name>`W`</name>
    <class_name>`Математическая связь`</class_name>
    <obj_type>`101`</obj_type>
    <start_bl_index>`0`</start_bl_index><start_port_index>`0`</start_port_index>
    <end_bl_index>`1`</end_bl_index><end_port_index>`0`</end_port_index>
  </object>
</page></project></Header>"""

BAD_POINTS = WIRE_ERRORS.replace(
    '<end_port_index>`0`</end_port_index>',
    '<end_port_index>`0`</end_port_index>'
    '<base_points><type>`26`</type><value>`не точки`</value></base_points>')

SKIPPED_CHILD = """<Header><project><page>
  <object>
    <name>`S`</name><class_name>`Субмодель`</class_name><obj_type>`102`</obj_type>
    <page><name></name>
      <object><name>`K`</name><class_name>`Усилитель`</class_name><obj_type>`100`</obj_type>
        <visual_props>
          <data><name>`Color`</name><value>`16777215`</value></data>
        </visual_props>
        <custom_params><data><name>`Y`</name><value>`[0]`</value></data></custom_params>
      </object>
    </page>
  </object>
</page></project></Header>"""


def test_numbered_object_tags_keep_order_and_wires():
    ir = parse_xprt(NUMBERED)
    assert len(ir.objects) == 2
    assert len(ir.wires) == 1
    assert len({item.id for item in ir.objects}) == 2
    wire = ir.wires[0]
    assert wire.start.object_name == "A"
    assert wire.end.object_name == "B"
    assert wire.start.resolved and wire.end.resolved
    with pytest.raises(ModelIRLimitError):
        parse_xprt(NUMBERED, limits=Limits(max_objects=1))
    with pytest.raises(ModelIRLimitError):
        parse_xprt(NUMBERED, limits=Limits(max_wires=0))


def test_plain_scalar_value_is_not_lost():
    ir = parse_xprt(PLAIN_VALUE)
    obj = ir.object_by_address("main::K")
    assert obj is not None
    assert obj.props["a"].value == "1"


def test_script_hashes_use_decoded_text():
    ir = parse_xprt(SCRIPT_HASH)
    obj = ir.object_by_address("main::K")
    assert obj is not None
    script = obj.scripts["Script"]
    assert script.length == 6
    assert script.sha256 == hashlib.sha256("a;\r\nb;".encode()).hexdigest()
    page_hash = ir.containers[0].script_hash
    assert page_hash == hashlib.sha256("x;\r\ny;".encode()).hexdigest()


def test_truncated_value_changes_content_hash():
    prefix = "x" * 4200
    first = PLAIN_VALUE.replace(
        "<value>1</value>", f"<value>`{prefix}A`</value>")
    second = PLAIN_VALUE.replace(
        "<value>1</value>", f"<value>`{prefix}B`</value>")
    one = parse_xprt(first)
    two = parse_xprt(second)
    assert one.object_by_address("main::K").props["a"].truncated is True
    assert one.meta.structure_hash == two.meta.structure_hash
    assert one.meta.content_hash != two.meta.content_hash


def test_filename_changes_structure_hash():
    first = parse_xprt(EXTERNAL_SUBMODEL)
    second = parse_xprt(EXTERNAL_SUBMODEL.replace("ext.sub", "other.sub"))
    assert first.meta.structure_hash != second.meta.structure_hash


def test_external_submodel_is_submodel_without_container():
    ir = parse_xprt(EXTERNAL_SUBMODEL)
    obj = ir.object_by_address("main::S")
    assert obj is not None
    assert obj.kind is ObjectKind.SUBMODEL
    assert obj.filename == "ext.sub"
    assert ir.coverage.external_submodels == 1
    assert len(ir.containers) == 1


def test_xml_without_page_is_refusal():
    with pytest.raises(XprtParseError):
        parse_xprt("<Header><project></project></Header>")


def test_dangling_start_is_unconnected_not_branch_error():
    ir = parse_xprt(DANGLING_START)
    wire = ir.wires[0]
    assert wire.start.kind is WireEndKind.UNCONNECTED
    assert wire.end.resolved is True
    assert ir.coverage.unconnected_ends == 1
    assert ir.coverage.unresolved_branches == 0
    assert ir.coverage.unresolved_ends == 0
    assert "branch_parent_unresolved" not in ir.coverage.discrepancy_counts


def test_wire_end_object_not_found_is_unresolved():
    ir = parse_xprt(WIRE_ERRORS.replace("<end_bl_index>`1`",
                                        "<end_bl_index>`99`"))
    assert ir.coverage.unresolved_ends == 1
    assert ir.coverage.discrepancy_counts["wire_end_unresolved"] == 1


def test_wire_port_out_of_range_is_unresolved():
    ir = parse_xprt(WIRE_ERRORS.replace(
        "<end_port_index>`0`", "<end_port_index>`5`"))
    assert ir.coverage.unresolved_ends == 1
    assert ir.coverage.discrepancy_counts["wire_port_out_of_range"] == 1


def test_wire_name_index_conflict_is_reported():
    ir = parse_xprt(WIRE_ERRORS.replace(
        "<end_bl_index>`1`</end_bl_index>",
        "<end_bl_index>`1`</end_bl_index>"
        "<end_bl_name>`C`</end_bl_name>"))
    assert ir.coverage.discrepancy_counts["end_index_name_conflict"] == 1
    assert ir.wires[0].end.resolved is True


def test_unparsed_points_are_reported():
    ir = parse_xprt(BAD_POINTS)
    assert ir.wires[0].points == ()
    assert ir.coverage.discrepancy_counts["wire_points_unparsed"] == 1


def test_nested_page_keeps_custom_params_and_skip_counts():
    ir = parse_xprt(SKIPPED_CHILD)
    obj = ir.object_by_address("main/S::K")
    assert obj is not None
    assert obj.params["Y"].value == "[0]"
    assert "Y" not in obj.props
    assert ir.coverage.skipped["visual_props"] == 1
    assert "custom_params" not in ir.coverage.skipped


def test_source_name_is_recorded(tmp_path):
    assert parse_xprt(MINIMAL).meta.source_name == ""
    path = tmp_path / "m.xprt"
    path.write_bytes(MINIMAL.encode("utf-8"))
    assert parse_xprt_file(path).meta.source_name == "m.xprt"


def test_structure_hash_changes_on_structural_edit():
    base = parse_xprt(MINIMAL)
    renamed = parse_xprt(MINIMAL.replace("`K`", "`K2`"))
    assert base.meta.structure_hash != renamed.meta.structure_hash


def test_bytes_and_file_byte_limits(tmp_path):
    with pytest.raises(ModelIRLimitError):
        parse_xprt(MINIMAL.encode("utf-8"), limits=Limits(max_bytes=10))
    path = tmp_path / "m.xprt"
    path.write_bytes(MINIMAL.encode("utf-8"))
    with pytest.raises(ModelIRLimitError):
        parse_xprt_file(path, limits=Limits(max_bytes=10))


def test_default_limits_allow_large_models():
    """Пределы по умолчанию вмещают крупные реальные выгрузки.

    Замер 02.12.2026: выгрузка крупной модели ЭВС360 весила 142 МБ и
    упиралась в старый предел 64 МиБ. Потолок поднят в 10 раз; это
    по-прежнему отказ для файла сверх него, а не отсутствие защиты.
    """
    from simintech_api.model_ir.xprt_model import (
        DEFAULT_MAX_BYTES, DEFAULT_MAX_OBJECTS, DEFAULT_MAX_WIRES)

    assert DEFAULT_MAX_BYTES == 640 * 1024 * 1024
    assert DEFAULT_MAX_OBJECTS == 1_000_000
    assert DEFAULT_MAX_WIRES == 2_000_000
    assert 142_310_574 < DEFAULT_MAX_BYTES
