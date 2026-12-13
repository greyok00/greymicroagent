"""tests/test_sections_splitter.py: splitter contract (spec rev 3)."""
from sections import split_sections, SECTION_LIMIT


def test_explicit_list_wins():
    secs, note = split_sections("whatever text", ["q one", "q two"])
    assert secs == [(1, "q one"), (2, "q two")]
    assert "sections" in note and "caller" in note


def test_marker_split_dot_separators():
    secs, _n = split_sections("Arizona process server fees · Iowa PI license · HIPAA BAA chat", None)
    assert [q for _, q in secs] == ["Arizona process server fees",
                                    "Iowa PI license",
                                    "HIPAA BAA chat"]


def test_marker_split_newlines_and_numbers():
    q = ("1. Arizona certified process server fees\n"
         "2. Iowa private investigator agency license\n"
         "- Phoenix web design pricing\n"
         "plain trailing line")
    secs, _n = split_sections(q, None)
    assert len(secs) == 4


def test_short_prompt_passthrough():
    secs, note = split_sections("why do cars rust", None)
    assert secs == []
    assert "single" in note


def test_long_prose_no_markers_is_single():
    q = ("a very long research question about many things " * 4).strip()
    secs, note = split_sections(q, None)
    assert secs == []
    assert "sections" in note  # ladder-style hint mentions the sections param


def test_cap_drops_surplus():
    explicit = [f"section {i}" for i in range(SECTION_LIMIT + 3)]
    secs, note = split_sections("x", explicit)
    assert len(secs) == SECTION_LIMIT
    assert "dropped" in note


def test_bad_explicit_type_is_ignored():
    secs, note = split_sections("why do cars rust", "not a list")
    assert secs == []
