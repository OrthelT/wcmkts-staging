"""Tests for the sidebar inputs shared by Structure Finder and Build Calculator."""

from types import SimpleNamespace

from pages.components.build_inputs import order_by_jumps, structure_label, structure_system_ids

_NAMES = {1: "Zeta", 2: "Alpha", 3: "Mid"}


class TestStructureSystemIds:
    def test_keeps_only_systems_with_a_structure_ordered_by_name(self):
        assert structure_system_ids(_NAMES, frozenset({1, 2})) == [2, 1]

    def test_a_structure_system_missing_from_the_jump_data_is_left_out(self):
        assert structure_system_ids(_NAMES, frozenset({3, 404})) == [3]

    def test_no_structures_gives_no_options(self):
        assert structure_system_ids(_NAMES, frozenset()) == []


def _structure(name, system_id):
    return SimpleNamespace(structure=name, system_id=system_id)


_STRUCTURES = [_structure("Beta", 10), _structure("Alpha", 30), _structure("Gamma", 20),
               _structure("Delta", 10)]
_JUMPS = {10: 2, 20: 0, 30: 5}


class TestOrderByJumps:
    def test_nearest_first_then_by_name(self):
        ordered = order_by_jumps(_STRUCTURES, _JUMPS)
        assert [s.structure for s in ordered] == ["Gamma", "Beta", "Delta", "Alpha"]

    def test_by_name_when_no_system_is_chosen(self):
        ordered = order_by_jumps(_STRUCTURES, None)
        assert [s.structure for s in ordered] == ["Alpha", "Beta", "Delta", "Gamma"]


class TestStructureLabel:
    def test_carries_the_distance_when_a_system_is_chosen(self):
        assert structure_label(_structure("Alpha", 30), _JUMPS) == "Alpha (5j)"

    def test_is_the_name_alone_when_no_system_is_chosen(self):
        assert structure_label(_structure("Alpha", 30), None) == "Alpha"
