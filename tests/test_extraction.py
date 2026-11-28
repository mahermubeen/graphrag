from graphrag.extraction import MAX_ENTITIES, parse_extraction
from graphrag.normalize import norm_name


def test_drops_dangling_self_and_duplicate_relations() -> None:
    raw = {
        "entities": [
            {"name": "Team Atlas", "type": "Team", "description": "owns billing"},
            {"name": "Billing Service", "type": "service", "description": ""},
            {"name": "the billing service", "type": "service", "description": "duplicate"},
        ],
        "relations": [
            {"source": "Team Atlas", "type": "Owns", "target": "Billing Service"},
            {"source": "Team Atlas", "type": "owns", "target": "billing service"},  # duplicate
            {"source": "Team Atlas", "type": "owns", "target": "Unknown Thing"},  # dangling
            {"source": "Team Atlas", "type": "is", "target": "Team Atlas"},  # self
            {"source": "", "type": "x", "target": "Billing Service"},  # invalid
        ],
    }
    out = parse_extraction(raw)
    assert [e.name for e in out.entities] == ["Team Atlas", "Billing Service"]
    assert out.entities[0].type == "team"
    assert [(r.source, r.type, r.target) for r in out.relations] == [
        ("Team Atlas", "owns", "Billing Service")
    ]


def test_caps_and_garbage() -> None:
    raw = {
        "entities": [{"name": f"E{i}", "type": "t", "description": ""} for i in range(100)],
        "relations": "nope",
    }
    out = parse_extraction(raw)
    assert len(out.entities) == MAX_ENTITIES and out.relations == []
    assert parse_extraction({}).entities == []


def test_norm_name() -> None:
    assert norm_name("The Billing Service!") == "billing service"
    assert norm_name("\uff34\uff25\uff21\uff2d  Atlas")  # full-width letters == "team atlas"
    assert norm_name("INC-2026-031") == "inc-2026-031"
