# Copyright (c) 2023, 2026, Oracle and/or its affiliates.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is designed to work with certain software (including
# but not limited to OpenSSL) that is licensed under separate terms, as
# designated in a particular file or component or in included license
# documentation.  The authors of MySQL hereby grant you an additional
# permission to link the program and your derivative works with the
# separately licensed software that they have either included with
# the program or referenced in the documentation.
#
# This program is distributed in the hope that it will be useful,  but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

import pytest

from ...lib.sdk import *


def test_get_interface_datatype():
    args = {
        "class_name": "MyEntity",
        "field": {"name": "field"},
        "sdk_language": "typescript",
        "nullable": True,
    }

    type = get_interface_datatype(**args)
    assert type == "IMyEntity_Field"

    args["field"]["db_column"] = {"datatype": "varchar", "not_null": True}

    type = get_interface_datatype(**args)
    assert type == "string"

    args["sdk_language"] = "python"
    type = get_interface_datatype(**args)
    assert type == "str"

    args["field"]["db_column"] = {"datatype": "int", "not_null": False}
    args["sdk_language"] = "typescript"

    type = get_interface_datatype(**args)
    assert type == "MaybeNull<number>"

    args["sdk_language"] = "python"
    type = get_interface_datatype(**args)
    assert type == "Optional[int]"

    args["nullable"] = False
    type = get_interface_datatype(**args)
    assert type == "int"

    args["sdk_language"] = "Unknown"

    type = get_interface_datatype(**args)
    assert type == "unknown"

    args["nullable"] = True
    args["unwrap"] = True
    args["sdk_language"] = "python"

    type = get_interface_datatype(**args)
    assert type == "int"


def test_get_datatype_mapping():
    datatype_map = {
        "typescript": {
            ("tinyint(1)", "bit(1)"): "boolean",
            (
                "tinyint",
                "smallint",
                "mediumint",
                "int",
                "float",
                "double",
            ): "number",
            ("json",): "JsonValue",
            ("GEOMETRY",): "Geometry",
            ("GEOMCOLLECTION",): "GeometryCollection",
            ("POINT",): "Point",
            ("MULTIPOINT",): "MultiPoint",
            ("LINESTRING",): "LineString",
            ("MULTILINESTRING",): "MultiLineString",
            ("POLYGON",): "Polygon",
            ("MULTIPOLYGON",): "MultiPolygon",
            ("varchar",): "string",
            ("bigint",): "BigInteger",
            (
                "numeric",
                "decimal",
            ): "Decimal",
            ("VECTOR",): "Vector",
        },
        "python": {
            ("tinyint(1)", "bit(1)"): "bool",
            (
                "tinyint",
                "smallint",
                "mediumint",
                "int",
            ): "int",
            (
                "float",
                "double",
            ): "float",
            (
                "decimal",
                "numeric",
            ): "Decimal",
            ("json",): "JsonValue",
            ("varchar",): "str",
            ("GEOMETRY",): "Geometry",
            ("GEOMCOLLECTION",): "GeometryCollection",
            ("POINT",): "Point",
            ("MULTIPOINT",): "MultiPoint",
            ("LINESTRING",): "LineString",
            ("MULTILINESTRING",): "MultiLineString",
            ("POLYGON",): "Polygon",
            ("MULTIPOLYGON",): "MultiPolygon",
            ("DATETIME", "TIMESTAMP"): "DateTime",
            ("DATE",): "Date",
            ("TIME",): "Time",
            ("YEAR",): "Year",
            ("VECTOR",): "Vector",
        },
        "Unknown": {
            ("varchar",): "unknown",
        },
    }

    for sdk_language, db_to_sdk_language_datatype_map in datatype_map.items():
        for (
            db_datatypes,
            expected_sdk_language_datatype,
        ) in db_to_sdk_language_datatype_map.items():
            for db_datatype in db_datatypes:
                assert expected_sdk_language_datatype == get_datatype_mapping(
                    db_datatype, sdk_language
                )


def test_datatype_is_primitive():
    args = {"client_datatype": "boolean", "sdk_language": "typescript"}
    is_native = datatype_is_primitive(**args)
    assert is_native is True

    args["client_datatype"] = "number"
    is_native = datatype_is_primitive(**args)
    assert is_native is True

    args["client_datatype"] = "string"
    is_native = datatype_is_primitive(**args)
    assert is_native is True

    args["client_datatype"] = "Unknown"
    is_native = datatype_is_primitive(**args)
    assert is_native is False

    args["client_datatype"] = "bool"
    args["sdk_language"] = "python"
    is_native = datatype_is_primitive(**args)
    assert is_native is True

    args["client_datatype"] = "float"
    is_native = datatype_is_primitive(**args)
    assert is_native is True

    args["client_datatype"] = "int"
    is_native = datatype_is_primitive(**args)
    assert is_native is True

    args["client_datatype"] = "str"
    is_native = datatype_is_primitive(**args)
    assert is_native is True

    args["client_datatype"] = "list"
    is_native = datatype_is_primitive(**args)
    assert is_native is True

    args["client_datatype"] = "tuple"
    is_native = datatype_is_primitive(**args)
    assert is_native is True

    args["client_datatype"] = "dict"
    is_native = datatype_is_primitive(**args)
    assert is_native is True

    args["client_datatype"] = "Unknown"
    is_native = datatype_is_primitive(**args)
    assert is_native is False

    # Feed an unknown SDK language
    args["sdk_language"] = "Unknown"
    is_native = datatype_is_primitive(**args)
    assert is_native is False


def test_field_can_be_cursor():
    field = {}

    can_be_cursor = field_can_be_cursor(field)
    assert can_be_cursor is False

    field["lev"] = 0

    can_be_cursor = field_can_be_cursor(field)
    assert can_be_cursor is False

    field["lev"] = 1

    can_be_cursor = field_can_be_cursor(field)
    assert can_be_cursor is False

    field["db_column"] = {"id_generation": "auto_inc"}

    can_be_cursor = field_can_be_cursor(field)
    assert can_be_cursor is True

    field["db_column"]["id_generation"] = None
    field["db_column"]["datatype"] = "timestamp"

    can_be_cursor = field_can_be_cursor(field)
    assert can_be_cursor is True


def test_substitute_imports_in_template():
    template = """// --- importLoopStart
import {
    // --- importRequiredDatatypesOnlyStart
    // --- importRequiredDatatypesOnlyEnd
} from "somewhere";
// --- importLoopEnd\n"""

    want = """import {
    foo,
} from "somewhere";\n"""

    res = substitute_imports_in_template(
        template=template, required_datatypes={"foo"}, sdk_language="typescript"
    )
    got = res.get("template")

    assert got == want

    want = """import {
    bar,
    foo,
} from "somewhere";\n"""

    res = substitute_imports_in_template(
        template=template, required_datatypes={"foo", "bar"}, sdk_language="typescript"
    )
    got = res.get("template")

    assert got == want

    template = """// --- importLoopStart
import {
    // --- importCreateOnlyStart
    foo,
    bar,
    // --- importCreateOnlyEnd
    // --- importUpdateOnlyStart
    baz,
    // --- importUpdateOnlyEnd
    // --- importReadOnlyStart
    qux,
    // --- importReadOnlyEnd
} from "somewhere";
// --- importLoopEnd\n"""

    want = """import {
    foo,
    bar,
    qux,
} from "somewhere";\n"""

    res = substitute_imports_in_template(
        template=template,
        enabled_crud_ops={"Read", "Create"},
        sdk_language="typescript",
    )
    got = res.get("template")

    assert got == want


def test_generate_function_interface():
    class_name = "MyServiceSakilaSumFuncParams"
    rest_obj = {"object_type": "FUNCTION"}
    obj = {
        "id": b"\xbd\x07oC\x91\xaaI\xc4\xdf\xf2\xb7eJ56\xa0",
        "rest_object_id": b"\x11\xefE\x1e\x8c\xc5\xc0\x01\xa9\xaa\n\x00'\x00\x00\t",
        "kind": "PARAMETERS",
        "position": 0,
        "sdk_options": None,
        "comments": None,
    }
    fields = [
        {
            "caption": "- b",
            "lev": 1,
            "position": 2,
            "id": b"=]\x0e}\xac~C\r\xdd\xfcv\xef\x0c|\x95\x1d",
            "represents_reference_id": None,
            "parent_reference_id": None,
            "data_mapping_id": b"\xbd\x07oC\x91\xaaI\xc4\xdf\xf2\xb7eJ56\xa0",
            "name": "b",
            "db_column": {
                "in": True,
                "out": False,
                "name": "b",
                "datatype": "int",
                "not_null": True,
                "is_unique": False,
                "is_primary": False,
                "is_generated": False,
            },
            "enabled": True,
            "allow_filtering": True,
            "allow_sorting": False,
            "no_check": False,
            "no_update": False,
            "sdk_options": None,
            "comments": None,
            "data_mapping_reference": None,
        },
        {
            "caption": "- a",
            "lev": 1,
            "position": 1,
            "id": b"\xb7\xd6H<\xdd\x03F\xeb\xae\x93VK6\xdb\x9e\xb9",
            "represents_reference_id": None,
            "parent_reference_id": None,
            "data_mapping_id": b"\xbd\x07oC\x91\xaaI\xc4\xdf\xf2\xb7eJ56\xa0",
            "name": "a",
            "db_column": {
                "in": True,
                "out": False,
                "name": "a",
                "datatype": "int",
                "not_null": True,
                "is_unique": False,
                "is_primary": False,
                "is_generated": False,
            },
            "enabled": True,
            "allow_filtering": True,
            "allow_sorting": False,
            "no_check": False,
            "no_update": False,
            "sdk_options": None,
            "comments": None,
            "data_mapping_reference": None,
        },
    ]

    rest_object_crud_ops = ["FUNCTIONCALL"]
    obj_endpoint = "https://localhost:8443/myService/sakila/sumFunc"

    got, _ = generate_interfaces(
        rest_obj, obj, fields, class_name, "python", rest_object_crud_ops, obj_endpoint
    )

    want = """class IMyServiceSakilaSumFuncParams(TypedDict, total=False):
    b: int
    a: int
    """

    assert got.rstrip() == want.rstrip()


def test_generate_interfaces():
    class_name = "Foo"
    rest_obj = {"object_type": "TABLE"}
    obj = {}
    fields = []
    rest_object_crud_ops = ["READ"]

    db_column = {
        "datatype": "varchar(3)",
        "not_null": True,
        "id_generation": "auto_inc",
        "is_primary": True,
    }
    fields = [
        {
            "lev": 1,
            "enabled": True,
            "db_column": db_column,
            "name": "bar",
            "allow_sorting": True,
        }
    ]

    want = """export interface IFoo {
    readonly bar?: string,
}

export type IFooSortable = ["bar"];

export interface IFooUniqueFilterable {
    bar?: string,
}

export interface IFooCursors {
    bar?: string,
}

"""

    got, _ = generate_interfaces(
        rest_obj, obj, fields, class_name, "typescript", rest_object_crud_ops
    )

    assert got == want

    rest_object_crud_ops = ["CREATE", "READ", "UPDATE", "DELETE"]
    want = """export interface INewFoo {
    bar?: string,
}

export interface IUpdateFoo {
    bar: string,
}

export interface IFoo {
    readonly bar?: string,
    update(): Promise<IFoo>,
    delete(): Promise<void>,
}

export type IFooSortable = ["bar"];

export interface IFooUniqueFilterable {
    bar?: string,
}

export interface IFooCursors {
    bar?: string,
}

"""

    got, _ = generate_interfaces(
        rest_obj, obj, fields, class_name, "typescript", rest_object_crud_ops
    )

    assert got == want

    obj_endpoint = "https://localhost:8443/myService/dummy/foo"
    obj_primary_key = "bar"
    join_field_block = "    bar: str | UndefinedDataClassField"

    mixins = []
    if obj_primary_key:
        mixins.extend(
            [
                f'\n\t_MrsDocumentUpdateMixin["I{class_name}Data", "I{class_name}", "I{class_name}Details"],',
                f'\n\t_MrsDocumentDeleteMixin["I{class_name}Data", "I{class_name}Filterable"],',
                "\n\t",
            ]
        )

    want = """class I{name}Details(IMrsResourceDetails, total=False):
    bar: str


class I{name}Data(TypedDict, total=False):
    bar: str


class INew{name}(TypedDict, total=False):
    bar: str


class IUpdate{name}(TypedDict):
    bar: str


{sdk_python_dataclass}


I{name}Field: TypeAlias = Literal[
    "bar",
]


I{name}NestedField: TypeAlias = None


class I{name}Selectable(TypedDict, total=False):
    bar: bool


class I{name}Sortable(TypedDict, total=False):
    bar: Order


class I{name}UniqueFilterable(TypedDict, total=False):
    bar: StringField


class I{name}Cursors(TypedDict, total=False):
    bar: StringField


""".format(
        name=class_name,
        sdk_python_dataclass=SDK_PYTHON_DATACLASS_TEMPLATE.format(
            name=class_name,
            join_field_block=join_field_block,
            obj_endpoint=obj_endpoint,
            field_profile=(
                "{\n"
                + f"{" "*16}"
                + f",\n{" "*16}".join(['"bar": str']).rstrip()
                + f"\n{" "*12}"
                + "}"
            ),
            primary_key_name=(
                None if obj_primary_key is None else f'"{obj_primary_key}"'
            ),
            mixins="".join(mixins),
        ).rstrip(),
    )

    got, _ = generate_interfaces(
        rest_obj,
        obj,
        fields,
        class_name,
        "python",
        rest_object_crud_ops,
        obj_endpoint=obj_endpoint,
    )

    assert got == want

    # PROCEDUREs
    got, _ = generate_interfaces(
        rest_obj={"object_type": "PROCEDURE"},
        obj={"kind": "RESULT"},
        fields=fields,
        class_name="Foo",
        rest_object_crud_ops=["PROCEDURECALL"],
        sdk_language="typescript",
    )

    want = """export interface IFoo {
    bar?: string,
}

export type ITaggedFoo = {
    type: "Foo",
    items: IFoo[],
} & JsonObject;

"""

    assert got == want

    want = """public struct INewFoo: Encodable {
    public var bar: String? = nil
}

public class IFoo: MrsDocument, SelfUpdatable, SelfDeletable {
    public typealias DocumentType = IFoo
    public typealias ModelType = FooDatabaseObject

    public let bar: String?

    private enum CodingKeys: String, CodingKey {
        case bar
    }

    public required init(from decoder: any Decoder) throws {
        let container: KeyedDecodingContainer<CodingKeys> = try decoder.container(keyedBy: CodingKeys.self)
        self.bar = try container.decodeIfPresent(String.self, forKey: .bar)
        try super.init(from: decoder)
    }

    public override func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(bar, forKey: .bar)
    }

    public override func getPrimaryKeyName() -> String? {
        return self.bar == nil ? nil : [String(self.bar!)].joined(separator: ",")
    }
}

enum IFooSelectable: String, CaseIterable {
    case bar = "bar"
}

enum IFooSortable: String, CaseIterable {
    case bar = "bar"
}

public struct IFooUniqueFilterable {
    public var bar: String
}

public struct IFooCursors {
    public var bar: String
}

"""

    got, _ = generate_interfaces(
        rest_obj, obj, fields, class_name, "swift", rest_object_crud_ops
    )

    assert got == want

    fields[0]["db_column"] = {"datatype": "varchar(3)", "not_null": True}
    rest_object_crud_ops = ["READ"]
    got, _ = generate_interfaces(
        rest_obj, obj, fields, class_name, "typescript", rest_object_crud_ops
    )

    want = """export interface IFoo {
    bar?: string,
}

export type IFooSortable = ["bar"];

type IFooUniqueFilterable = never;

type IFooCursors = never;

"""

    assert got == want


def test_nested_custom_datatype_import():
    # test that custom datatypes are imported
    # using "unnest" reduces the code path and simplifies the test
    parent_field = {"represents_reference_id": 1, "data_mapping_reference": {"unnest": True}}
    fields = [
        {
            "enabled": True,
            "parent_reference_id": 1,
            "db_column": {"datatype": "year", "not_null": True},
        }
    ]
    required_datatypes = set()
    _ = generate_nested_interfaces(
        obj_interfaces=[],
        class_name="",
        reference_class_name_suffix="",
        fields=fields,
        reference_obj={},
        parent_field=parent_field,
        parent_interface_fields={},
        required_datatypes=required_datatypes,
        sdk_language="python",
    )
    assert required_datatypes == {"Year"}


def nested_view_fields():
    """The fields of /team: drivers[] with awards[] and a car, an unnested owner."""

    def column(name, parent=None, lev=1, primary=False, not_null=False):
        return {
            "lev": lev,
            "enabled": True,
            "name": name,
            "parent_reference_id": parent,
            "allow_filtering": True,
            "db_column": {
                "name": name,
                "datatype": "int" if primary else "varchar(9)",
                "not_null": primary or not_null,
                "is_primary": primary,
                "id_generation": "auto_inc" if primary else None,
            },
        }

    def reference(name, ref_id, kind, parent=None, lev=1, unnest=False):
        return {
            "lev": lev,
            "enabled": True,
            "name": name,
            "parent_reference_id": parent,
            "represents_reference_id": ref_id,
            "allow_filtering": True,
            "data_mapping_reference": {
                "unnest": unnest,
                "reference_mapping": {"kind": kind},
            },
        }

    return [
        column("id", primary=True),
        # the same name is optional in a driver
        column("name", not_null=True),
        reference("drivers", "r1", "1:n"),
        column("id", "r1", 2, primary=True),
        column("name", "r1", 2),
        reference("awards", "r2", "1:n", "r1", 2),
        column("title", "r2", 3, not_null=True),
        reference("car", "r3", "n:1", "r1", 2),
        column("plate", "r3", 3),
        reference("owner", "r4", "n:1", unnest=True),
        column("ownerName", "r4", 2),
        reference("sponsor", "r5", "n:1"),
        column("brand", "r5", 2),
    ]


def test_interfaces_of_nested_rows():
    def declarations(language):
        got, datatypes = generate_interfaces(
            # the class name ends with the name of the table
            {"object_type": "TABLE", "name": "team"},
            {},
            nested_view_fields(),
            "ShopTeam",
            language,
            ["CREATE", "READ", "UPDATE", "DELETE"],
        )
        return got, datatypes

    got, datatypes = declarations("typescript")

    assert "MaybeNull" in datatypes
    assert """export interface INewShopTeam_Drivers_Awards {
    title: MaybeNull<string>,
}
""".replace("MaybeNull<string>", "string") in got
    assert """export interface INewShopTeam_Drivers {
    id?: number,
    name?: MaybeNull<string>,
    awards?: INewShopTeam_Drivers_Awards[],
    car?: MaybeNull<INewShopTeam_Drivers_Car>,
}
""" in got
    # new rows can be part of an update
    assert """export interface IUpdateShopTeam_Drivers {
    id?: number,
    name?: MaybeNull<string>,
    awards?: IUpdateShopTeam_Drivers_Awards[],
    car?: MaybeNull<IUpdateShopTeam_Drivers_Car>,
}
""" in got
    assert """export interface INewShopTeam {
    id?: number,
    name: string,
    drivers?: INewShopTeam_Drivers[],
    ownerName?: MaybeNull<string>,
    sponsor?: MaybeNull<INewShopTeam_Sponsor>,
}
""" in got
    assert """export interface IUpdateShopTeam {
    id: number,
    name: string,
    drivers?: IUpdateShopTeam_Drivers[],
    ownerName?: MaybeNull<string>,
    sponsor?: MaybeNull<IUpdateShopTeam_Sponsor>,
}
""" in got
    assert """export interface IShopTeam {
    readonly id?: number,
    name?: string,
    drivers?: IShopTeam_Drivers[],
    ownerName?: MaybeNull<string>,
    sponsor?: MaybeNull<IShopTeam_Sponsor>,
    update(): Promise<IShopTeam>,
    delete(): Promise<void>,
}
""" in got

    got, _ = declarations("python")

    assert """class INewShopTeam_Drivers(TypedDict, total=False):
    id: int
    name: Optional[str]
    awards: list[INewShopTeam_Drivers_Awards]
    car: Optional[INewShopTeam_Drivers_Car]
""" in got
    assert "    sponsor: Optional[IShopTeam_Sponsor] | UndefinedDataClassField\n" in got
    assert '    "drivers.awards.title",\n' in got
    assert '    "drivers.car.plate",\n' in got

    got, _ = declarations("swift")

    assert "    public var awards: [IShopTeam_Drivers_Awards]?\n" in got
    assert "    public var sponsor: IShopTeam_Sponsor?\n" in got


def test_nested_interfaces_do_not_take_the_names_of_other_views():
    # a view of the nested table on its own has the class name ShopSponsor, one with the path
    # /teamSponsor has ShopTeamSponsor
    got, _ = generate_interfaces(
        {"object_type": "TABLE", "name": "team"},
        {},
        nested_view_fields(),
        "ShopTeam",
        "typescript",
        ["READ"],
    )

    assert "interface IShopSponsor " not in got
    assert "interface IShopTeamSponsor " not in got
    assert "interface IShopTeam_Sponsor " in got


def test_nested_interfaces_do_not_take_derived_names():
    # IShopTeamDetails is the type of the fields of a team
    fields = nested_view_fields()
    for field in fields:
        if field["name"] == "drivers":
            field["name"] = "details"

    got, _ = generate_interfaces(
        {"object_type": "TABLE", "name": "team"}, {}, fields, "ShopTeam", "python", ["READ"]
    )

    assert got.count("class IShopTeamDetails(") == 1
    assert got.count("class IShopTeam_Details(") == 1


@pytest.mark.parametrize(
    "datatype, want",
    [
        ("IShopTeam_Drivers", "INewShopTeam_Drivers"),
        ("list[IShopTeam_Drivers]", "list[INewShopTeam_Drivers]"),
        ("MaybeNull<ImyTeam_Sponsor>", "MaybeNull<INewmyTeam_Sponsor>"),
        ("I_1svcTeam_Sponsor", "INew_1svcTeam_Sponsor"),
    ],
)
def test_prefix_interface_name(datatype, want):
    assert prefix_interface_name(datatype, "New") == want


def test_number_fields_of_all_levels():
    fields = nested_view_fields()
    for field in fields:
        if field["name"] == "id":
            field["db_column"]["datatype"] = "bigint"
        if field["name"] == "plate":
            field["db_column"]["datatype"] = "decimal(5,2)"

    code = substitute_objects_in_template(
        service={"url_context_root": "/shop"},
        schema={"id": b"1", "request_path": "/db"},
        template=(
            "// --- objectLoopStart\n"
            "[${obj_bigint_field_list}] [${obj_fixed_point_field_list}]\n"
            "// --- objectLoopEnd\n"
        ),
        sdk_language="typescript",
        session=None,
        service_url="",
        rest_objs=[
            {
                "id": b"0" * 16,
                "name": "team",
                "request_path": "/team",
                "object_type": "TABLE",
                "crud_operations": ["READ"],
                "data_mappings": [{"name": "Team", "kind": "RESULT", "fields": fields}],
            }
        ],
    )

    assert code["template"] == '["id"] ["plate"]\n'


def test_generate_field_enum():
    field_enum = generate_field_enum("Foo")
    assert field_enum == ""

    field_enum = generate_field_enum("Foo", ["bar"])
    assert field_enum == ""

    field_enum = generate_field_enum("Foo", ["bar"], "typescript")
    assert field_enum == ""

    field_enum = generate_field_enum("Foo", [], "python")
    assert field_enum == "IFooField: TypeAlias = None\n\n\n"

    field_enum = generate_field_enum("Foo", None, "python")
    assert field_enum == "IFooField: TypeAlias = None\n\n\n"

    field_enum = generate_field_enum("Foo", ["bar", "baz"], "python")
    assert field_enum == """IFooField: TypeAlias = Literal[
    "bar",
    "baz",
]\n\n\n"""


def test_generate_type_declaration_field():
    type_declaration_field = generate_type_declaration_field(
        name="foo", value="bar", sdk_language="typescript"
    )
    assert type_declaration_field == "    foo: bar,\n"

    type_declaration_field = generate_type_declaration_field(
        name="foo", value="bar", sdk_language="typescript", non_mandatory=True
    )
    assert type_declaration_field == "    foo?: bar,\n"

    type_declaration_field = generate_type_declaration_field(
        name="foo", value="bar", sdk_language="python"
    )
    assert type_declaration_field == "    foo: bar\n"

    type_declaration_field = generate_type_declaration_field(
        name="foo", value="bar", sdk_language="python", non_mandatory=True
    )
    assert type_declaration_field == "    foo: NotRequired[bar]\n"

    type_declaration_field = generate_type_declaration_field(
        name="foo", value=["bar"], sdk_language="typescript"
    )
    assert type_declaration_field == "    foo: bar[],\n"

    type_declaration_field = generate_type_declaration_field(
        name="foo", value=["bar"], sdk_language="typescript", non_mandatory=True
    )
    assert type_declaration_field == "    foo?: bar[],\n"

    type_declaration_field = generate_type_declaration_field(
        name="foo", value=["bar"], sdk_language="python"
    )
    assert type_declaration_field == "    foo: list[bar]\n"

    type_declaration_field = generate_type_declaration_field(
        name="foo", value=["bar"], sdk_language="python", non_mandatory=True
    )
    assert type_declaration_field == "    foo: NotRequired[list[bar]]\n"

    # test that the language convention is being applied
    type_declaration_field = generate_type_declaration_field(
        name="fooBar", value="baz", sdk_language="python"
    )
    assert type_declaration_field == "    foo_bar: baz\n"

    type_declaration_field = generate_type_declaration_field(
        name="fooBar", value="baz", sdk_language="python", non_mandatory=True
    )
    assert type_declaration_field == "    foo_bar: NotRequired[baz]\n"


def test_generate_type_declaration_placeholder():
    type_declaration_placeholder = generate_type_declaration_placeholder(
        name="Foo", sdk_language="typescript"
    )
    assert type_declaration_placeholder == "type IFoo = never;\n\n"

    type_declaration_placeholder = generate_type_declaration_placeholder(
        name="Foo", sdk_language="python"
    )
    assert type_declaration_placeholder == "IFoo: TypeAlias = None\n\n\n"

    type_declaration_placeholder = generate_type_declaration_placeholder(
        name="Foo", sdk_language="python", is_unpacked=False
    )
    assert type_declaration_placeholder == "IFoo: TypeAlias = None\n\n\n"

    type_declaration_placeholder = generate_type_declaration_placeholder(
        name="Foo", sdk_language="python", is_unpacked=True
    )
    assert type_declaration_placeholder == "class IFoo(TypedDict):\n    pass\n\n\n"


def test_generate_type_declaration():
    type_declaration = generate_type_declaration("Foo")
    assert type_declaration == ""

    type_declaration = generate_type_declaration("Foo", ["Bar", "Baz"])
    assert type_declaration == ""

    type_declaration = generate_type_declaration("Foo", ["Bar", "Baz"], {"qux": "quux"})
    assert type_declaration == ("""export type IFoo = {
    qux: quux,
} & Bar & Baz;

""")

    type_declaration = generate_type_declaration(
        "Foo", ["Bar", "Baz"], {"qux": "quux"}, "python"
    )
    assert type_declaration == ("""class IFoo(TypedDict, Bar, Baz):
    qux: quux


""")

    type_declaration = generate_type_declaration(
        name="Foo",
        fields={"bar": "baz", "qux": "quux"},
        sdk_language="python",
        non_mandatory_fields={"qux"},
    )
    assert type_declaration == ("""class IFoo(TypedDict):
    bar: baz
    qux: NotRequired[quux]


""")

    type_declaration = generate_type_declaration(
        name="Foo",
        parents=["Bar", "Baz"],
        fields={"qux": "quux"},
        ignore_base_types=True,
        sdk_language="python",
    )
    assert type_declaration == ("""class IFoo(Bar, Baz):
    qux: quux


""")

    fields = {"qux": "quux"}
    type_declaration = generate_type_declaration(
        name="Foo", fields=fields, non_mandatory_fields=set(fields)
    )
    assert type_declaration == ("""export interface IFoo {
    qux?: quux,
}

""")

    type_declaration = generate_type_declaration(
        name="Foo",
        fields=fields,
    )
    assert type_declaration == ("""export interface IFoo {
    qux: quux,
}

""")

    type_declaration = generate_type_declaration(
        name="Foo",
        fields=fields,
        non_mandatory_fields=set(fields),
        sdk_language="python",
    )
    assert type_declaration == ("""class IFoo(TypedDict, total=False):
    qux: quux


""")

    fields.update({"corge": "grault"})
    type_declaration = generate_type_declaration(
        name="Foo",
        fields=fields,
        sdk_language="python",
    )
    assert type_declaration == ("""class IFoo(TypedDict):
    qux: quux
    corge: grault


""")

    type_declaration = generate_type_declaration(
        name="Foo", fields=fields, non_mandatory_fields={"qux"}, sdk_language="python"
    )
    assert type_declaration == ("""class IFoo(TypedDict):
    qux: NotRequired[quux]
    corge: grault


""")

    type_declaration = generate_type_declaration(name="Foo", fields=[])
    assert type_declaration == ""

    type_declaration = generate_type_declaration(
        name="Foo", fields=[], requires_placeholder=True, sdk_language="typescript"
    )
    assert type_declaration == "type IFoo = never;\n\n"

    type_declaration = generate_type_declaration(
        name="Foo", fields=[], requires_placeholder=True, sdk_language="python"
    )
    assert type_declaration == "IFoo: TypeAlias = None\n\n\n"


def test_generate_data_class():
    # TypeScript
    fields = {"foo": "baz", "bar": "qux"}
    data_class = generate_data_class(
        "Foobar", fields, "typescript", ["CREATE", "READ", "UPDATE", "DELETE"]
    )
    assert data_class == generate_type_declaration(
        name="Foobar",
        fields=fields,
        sdk_language="typescript",
        non_mandatory_fields=set(fields),
    )

    # Python
    obj_endpoint = "https://localhost:8443/myService/dummy/foo"
    obj_primary_key = None
    join_field_block = (
        "    foo: baz | UndefinedDataClassField\n"
        + "    bar_baz: qux | UndefinedDataClassField"
    )

    test_cases_rest_object_crud_ops = [
        [],
        ["UPDATE"],
        ["DELETE"],
        ["UPDATE", "DELETE"],
    ]
    name = "Foobar"

    obj_input_prk_fields = [[], [], ["fooId"], ["fooId"], ["fooId1", "fooId2"]]
    obj_output_prk_fields = [[], [], ["foo_id"], ["foo_id"], ["foo_id1", "foo_id2"]]

    for rest_object_crud_ops in test_cases_rest_object_crud_ops:
        for idx, obj_prk_fields in enumerate(obj_input_prk_fields):
            rest_object_delete_op = []
            mixins = []

            if len(obj_prk_fields) > 0:
                if "UPDATE" in rest_object_crud_ops:
                    mixins.append(
                        f'\n\t_MrsDocumentUpdateMixin["I{name}Data", "I{name}", "I{name}Details"],'
                    )
                if "DELETE" in rest_object_crud_ops:
                    mixins.append(
                        f'\n\t_MrsDocumentDeleteMixin["I{name}Data", "I{name}Filterable"],'
                    )
                if mixins:
                    mixins.append("\n\t")

            data_class = generate_data_class(
                name,
                {"foo": "baz", "barBaz": "qux"},
                "python",
                rest_object_crud_ops + rest_object_delete_op,
                obj_endpoint=obj_endpoint,
                primary_key_fields=obj_prk_fields,
            )

            assert data_class == SDK_PYTHON_DATACLASS_TEMPLATE.format(
                name=name,
                join_field_block=join_field_block,
                obj_endpoint=obj_endpoint,
                field_profile=(
                    "{\n"
                    + f"{" "*16}"
                    + f",\n{" "*16}".join(['"foo": baz', '"bar_baz": qux']).rstrip()
                    + f"\n{" "*12}"
                    + "}"
                ),
                primary_key_name=(
                    f'"{','.join(obj_output_prk_fields[idx])}"'
                    if len(obj_prk_fields) > 0
                    else None
                ),
                mixins="".join(mixins),
            )


def test_generate_literal_type():
    literal = generate_literal_type(["foo", "bar"], "typescript")
    assert literal == '"foo" | "bar"'

    literal = generate_literal_type(["foo", "bar"], "python")
    assert literal == """Literal[
    "foo",
    "bar",
]"""


def test_generate_selectable():
    selectable = generate_selectable("Foo", {"bar": "baz", "qux": "quux"}, "typescript")
    assert selectable == ""

    selectable = generate_selectable("Foo", {"bar": "baz", "qux": "quux"}, "python")
    assert selectable == (
        "class IFooSelectable(TypedDict, total=False):\n"
        + "    bar: bool\n"
        + "    qux: bool\n\n\n"
    )


def test_generate_sortable():
    sortable = generate_sortable("Foo", {"bar": "baz", "qux": "quux"}, "typescript")
    assert sortable == 'export type IFooSortable = ["bar", "qux"];\n\n'

    sortable = generate_sortable(name="Foo")
    assert sortable == "export type IFooSortable = [];\n\n"

    sortable = generate_sortable("Foo", {"bar": "baz", "qux": "quux"}, "python")
    assert sortable == (
        "class IFooSortable(TypedDict, total=False):\n"
        + "    bar: Order\n"
        + "    qux: Order\n\n\n"
    )

    sortable = generate_sortable(name="Foo", sdk_language="python")
    assert sortable == "IFooSortable: TypeAlias = None\n\n\n"


def test_generate_union():
    union = generate_union("Foo", ["Bar", "Baz"], "typescript")
    assert union == "export type Foo = Bar | Baz;\n\n"

    union = generate_union("Foo", ["Bar", "Baz"], "python")
    assert union == "Foo: TypeAlias = Bar | Baz\n\n\n"


def test_field_is_required():
    obj = {"row_ownership_field_id": None}
    field = {
        "id": 42,
        "lev": 1,
        "db_column": {"not_null": True, "id_generation": None, "column_default": None},
    }
    is_required = field_is_required(field, obj)
    assert is_required == True

    field["db_column"]["not_null"] = False
    is_required = field_is_required(field, obj)
    assert is_required == False

    field["db_column"]["not_null"] = True
    field["db_column"]["id_generation"] = "auto_inc"
    is_required = field_is_required(field, obj)
    assert is_required == False

    field["db_column"]["not_null"] = True
    field["db_column"]["id_generation"] = None
    field["db_column"]["column_default"] = "CURRENT_TIMESTAMP"
    is_required = field_is_required(field, obj)
    assert is_required == False

    obj["row_ownership_field_id"] = 42
    field["db_column"]["id_generation"] = None
    field["db_column"]["column_default"] = None
    is_required = field_is_required(field, obj)
    assert is_required == False


def test_field_is_sortable():
    field = {}
    assert field_is_sortable(field) is False

    field["allow_sorting"] = True
    assert field_is_sortable(field) is True

    field["allow_sorting"] = False
    assert field_is_sortable(field) is False


def test_object_is_routine():
    assert object_is_routine({"object_type": "PROCEDURE"}) == True
    assert object_is_routine({"object_type": "FUNCTION"}) == True
    assert object_is_routine({"object_type": "SCRIPT"}) == True
    assert object_is_routine({"object_type": "VIEW"}) == False
    assert object_is_routine({"object_type": "TABLE"}) == False

    assert (
        object_is_routine({"object_type": "PROCEDURE"}, of_type={"PROCEDURE"}) == True
    )
    assert (
        object_is_routine(
            {"object_type": "PROCEDURE"}, of_type={"PROCEDURE", "FUNCTION"}
        )
        == True
    )
    assert (
        object_is_routine({"object_type": "PROCEDURE"}, of_type={"PROCEDURE", "SCRIPT"})
        == True
    )
    assert (
        object_is_routine(
            {"object_type": "PROCEDURE"}, of_type={"PROCEDURE", "FUNCTION", "SCRIPT"}
        )
        == True
    )
    assert (
        object_is_routine({"object_type": "PROCEDURE"}, of_type={"FUNCTION"}) == False
    )
    assert object_is_routine({"object_type": "PROCEDURE"}, of_type={"SCRIPT"}) == False
    assert (
        object_is_routine({"object_type": "PROCEDURE"}, of_type={"FUNCTION", "SCRIPT"})
        == False
    )


def test_generate_identifier():
    value = generate_identifier(value="foo", primitive="class", existing_identifiers=[])
    assert value == "Foo"

    value = generate_identifier(
        value="fooBar", primitive="class", existing_identifiers=[]
    )
    assert value == "FooBar"

    value = generate_identifier(
        value="foo_bar", primitive="class", existing_identifiers=[]
    )
    assert value == "FooBar"

    value = generate_identifier(value="foo", existing_identifiers=[])
    assert value == "foo"

    value = generate_identifier(value="foo_bar", existing_identifiers=[])
    assert value == "fooBar"

    value = generate_identifier(value="Foo", existing_identifiers=[])
    assert value == "foo"

    value = generate_identifier(
        value="fooBar", sdk_language="python", existing_identifiers=[]
    )
    assert value == "foo_bar"

    value = generate_identifier(
        value="FooBar", sdk_language="python", existing_identifiers=[]
    )
    assert value == "foo_bar"

    value = generate_identifier(value="/1", existing_identifiers=[])
    assert value == "_1"

    value = generate_identifier(value="/_1", existing_identifiers=[])
    assert value == "_1"

    existing_identifiers = ["_1"]
    value = generate_identifier(value="/_1", existing_identifiers=existing_identifiers)
    assert value == "_11"
    assert existing_identifiers == ["_1", "_1"]

    existing_identifiers = ["_1", "_1"]
    value = generate_identifier(value="/_1", existing_identifiers=existing_identifiers)
    assert value == "_12"
    assert existing_identifiers == ["_1", "_1", "_1"]


def test_generate_tuple():
    tup = generate_tuple(name="Foo", values={"bar", "baz"})
    assert tup == 'export type Foo = ["bar", "baz"];\n\n'

    tup = generate_tuple(name="Foo")
    assert tup == "export type Foo = [];\n\n"

    tup = generate_tuple(name="Foo", values={"bar", "baz"}, sdk_language="python")
    assert tup == 'Foo: TypeAlias = tuple[Literal["bar"], Literal["baz"]]\n\n\n'

    tup = generate_tuple(name="Foo", sdk_language="python")
    assert tup == "Foo: TypeAlias = tuple[()]\n\n\n"


def test_get_top_level_keywords():
    keywords = get_top_level_keywords()
    assert keywords == ["authenticate", "deauthenticate", "getAuthApps", "getMetadata"]

    keywords = get_top_level_keywords(resource="schema")
    assert keywords == ["getMetadata"]

    keywords = get_top_level_keywords(resource="object")
    assert keywords == ["getMetadata"]

    keywords = get_top_level_keywords(resource="service", sdk_language="python")
    assert keywords == [
        "authenticate",
        "deauthenticate",
        "get_auth_apps",
        "get_metadata",
    ]

    keywords = get_top_level_keywords(resource="schema", sdk_language="python")
    assert keywords == ["get_metadata"]

    keywords = get_top_level_keywords(resource="object", sdk_language="python")
    assert keywords == ["get_metadata"]
