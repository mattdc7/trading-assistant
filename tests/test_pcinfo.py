from engine import pcinfo


def test_pc_check_saves_a_reading(tmp_path):
    info = pcinfo.check(tmp_path)
    assert info and info["cores"] and info["drives"]
    assert info["ram_total_gb"] is None or info["ram_total_gb"] > 0
    assert pcinfo.last(tmp_path)["checked"] == info["checked"]
    assert pcinfo.last(tmp_path / "nothing") is None
