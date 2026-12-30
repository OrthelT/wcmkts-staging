"""Tests for the SDE reads behind the Build Calculator: recipes and the jump graph."""

import pandas as pd
import pytest
from sqlalchemy import create_engine, text

from domain.build_plan import MANUFACTURING, REACTION, Decryptor
from repositories.sde_repo import (
    SystemGraph,
    _get_decryptors_impl,
    _get_industry_recipes_impl,
    _get_system_graph_impl,
    _get_type_details_impl,
)


class _SqliteReader:
    """Stands in for BaseRepository: read_df runs the query on a real SQLite DB."""

    def __init__(self, engine):
        self.engine = engine

    def read_df(self, query, params=None):
        with self.engine.connect() as conn:
            return pd.read_sql_query(query, conn, params=params)


@pytest.fixture
def sde_reader(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'sde.db'}")
    statements = [
        "CREATE TABLE sdetypes (typeID INTEGER PRIMARY KEY, typeName TEXT, groupID INTEGER, "
        "groupName TEXT, categoryID INTEGER, published INTEGER)",
        "CREATE TABLE industryActivityProducts (typeID INTEGER, activityID INTEGER, "
        "productTypeID INTEGER, quantity INTEGER)",
        "CREATE TABLE industryActivityMaterials (typeID INTEGER, activityID INTEGER, "
        "materialTypeID INTEGER, quantity INTEGER)",
        "CREATE TABLE invTypeReactions (reactionTypeID INTEGER, input INTEGER, "
        "typeID INTEGER, quantity INTEGER)",
        # Published ship and blueprint; unpublished duplicate blueprint 902.
        "INSERT INTO sdetypes VALUES (1, 'Ship', 26, 'Cruiser', 6, 1), "
        "(901, 'Ship Blueprint', 106, 'Blueprint', 9, 1), "
        "(902, 'Old Ship Blueprint', 106, 'Blueprint', 9, 0), "
        "(2, 'Hidden Item', 26, 'Cruiser', 6, 0), "
        "(903, 'Hidden Item Blueprint', 106, 'Blueprint', 9, 1), "
        "(4, 'Goo', 429, 'Composite', 4, 1)",
        "INSERT INTO industryActivityProducts VALUES (901, 1, 1, 1), (902, 1, 1, 1), "
        "(903, 1, 2, 1), (901, 8, 77, 1)",
        "INSERT INTO industryActivityMaterials VALUES (901, 1, 34, 100), (901, 1, 4, 20), "
        "(902, 1, 34, 999), (903, 1, 34, 5), (904, 11, 16634, 100), (904, 11, 4051, 5), "
        "(901, 8, 20410, 2)",
        "INSERT INTO invTypeReactions VALUES (904, 0, 4, 200), (904, 1, 16634, 100), "
        "(904, 1, 4051, 5)",
        "CREATE TABLE dgmTypeAttributes (typeID INTEGER, attributeID INTEGER, "
        "valueInt INTEGER, valueFloat FLOAT)",
        # Two decryptors, one unpublished, one missing its run modifier, and a
        # legacy racial decryptor in another group.
        "INSERT INTO sdetypes VALUES "
        "(34206, 'Symmetry Decryptor', 1304, 'Generic Decryptor', 35, 1), "
        "(34201, 'Accelerant Decryptor', 1304, 'Generic Decryptor', 35, 1), "
        "(34299, 'Retired Decryptor', 1304, 'Generic Decryptor', 35, 0), "
        "(34298, 'Broken Decryptor', 1304, 'Generic Decryptor', 35, 1), "
        "(23178, 'Old Racial Decryptor', 731, 'Decryptors - Gallente', 35, 1)",
        # The SDE stores a value in either column.
        "INSERT INTO dgmTypeAttributes VALUES (34201, 1112, 1.2, NULL), (34201, 1113, 2, NULL), "
        "(34201, 1114, 10, NULL), (34201, 1124, 1, NULL), (34201, 422, 1, NULL), "
        "(34206, 1112, NULL, 1.0), (34206, 1113, NULL, 1.0), (34206, 1114, NULL, 8.0), "
        "(34206, 1124, NULL, 2.0), "
        "(34299, 1112, 1, NULL), (34299, 1113, 1, NULL), (34299, 1114, 1, NULL), "
        "(34299, 1124, 1, NULL), "
        "(34298, 1112, 1, NULL), (34298, 1113, 1, NULL), (34298, 1114, 1, NULL), "
        "(23178, 1112, 1, NULL), (23178, 1113, 1, NULL), (23178, 1114, 1, NULL), "
        "(23178, 1124, 1, NULL)",
    ]
    with engine.begin() as conn:
        for statement in statements:
            conn.execute(text(statement))
    yield _SqliteReader(engine)
    engine.dispose()


class TestGetIndustryRecipesImpl:
    def test_manufacturing_recipe_uses_the_published_blueprint(self, sde_reader):
        recipe = _get_industry_recipes_impl(sde_reader)[1]
        assert recipe.blueprint_id == 901
        assert recipe.activity == MANUFACTURING
        assert recipe.units_per_run == 1
        assert recipe.materials == ((4, 20), (34, 100))

    def test_reaction_recipe_comes_from_inv_type_reactions(self, sde_reader):
        recipe = _get_industry_recipes_impl(sde_reader)[4]
        assert recipe.blueprint_id == 904
        assert recipe.activity == REACTION
        assert recipe.units_per_run == 200
        assert recipe.materials == ((4051, 5), (16634, 100))

    def test_unpublished_products_and_other_activities_are_left_out(self, sde_reader):
        assert set(_get_industry_recipes_impl(sde_reader)) == {1, 4}


class TestGetTypeDetailsImpl:
    def test_returns_group_names_for_the_requested_types(self, sde_reader):
        df = _get_type_details_impl(sde_reader, (1, 4)).set_index("typeID")
        assert df.loc[4, "groupName"] == "Composite"
        assert df.loc[1, "typeName"] == "Ship"
        assert list(df.columns) == ["typeName", "groupID", "groupName", "categoryID"]


class TestGetDecryptorsImpl:
    def test_returns_published_generic_decryptors_with_all_modifiers_by_name(self, sde_reader):
        assert _get_decryptors_impl(sde_reader) == [
            Decryptor(34201, "Accelerant Decryptor", 1.2, 2, 10, 1),
            Decryptor(34206, "Symmetry Decryptor", 1.0, 1, 8, 2),
        ]


class TestSystemGraph:
    # A - B - C - D, with E off B.
    GRAPH = SystemGraph(
        names={1: "A", 2: "B", 3: "C", 4: "D", 5: "E"},
        neighbors={1: (2,), 2: (1, 3, 5), 3: (2, 4), 4: (3,), 5: (2,)},
    )

    def test_counts_the_shortest_route(self):
        assert self.GRAPH.jumps_from(1, 10) == {1: 0, 2: 1, 3: 2, 5: 2, 4: 3}

    def test_stops_at_max_jumps(self):
        assert self.GRAPH.jumps_from(1, 1) == {1: 0, 2: 1}

    def test_zero_jumps_is_the_origin_only(self):
        assert self.GRAPH.jumps_from(3, 0) == {3: 0}

    def test_unknown_origin_is_empty(self):
        assert self.GRAPH.jumps_from(99, 5) == {}


class TestGetSystemGraphImpl:
    def test_loads_names_and_neighbors(self, tmp_path):
        path = tmp_path / "jumps.csv"
        path.write_text("system_id,system_name,neighbors\n1,A,2\n2,B,1 3\n3,C,2\n")
        graph = _get_system_graph_impl(path)
        assert graph.names == {1: "A", 2: "B", 3: "C"}
        assert graph.neighbors == {1: (2,), 2: (1, 3), 3: (2,)}

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            _get_system_graph_impl(tmp_path / "absent.csv")

    def test_shipped_file_is_symmetric_and_named(self):
        graph = _get_system_graph_impl()
        assert graph.names[30000240] == "4-HWWF"
        assert set(graph.neighbors) == set(graph.names)
        for system_id, linked in graph.neighbors.items():
            assert linked, system_id
            for neighbor in linked:
                assert system_id in graph.neighbors[neighbor]
