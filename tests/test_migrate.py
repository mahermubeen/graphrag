from graphrag.migrate import migration_files


def test_migrations_ship_inside_the_package_in_order() -> None:
    names = [f.name for f in migration_files()]
    assert names[:2] == ["0001_init.sql", "0002_processing_and_extraction_markers.sql"]
    assert names == sorted(names)
