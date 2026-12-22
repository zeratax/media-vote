"""The Leaving-soon CSS block: what it marks, how it is escaped, and that splicing it in and out
never changes the rest of the owner's custom CSS."""

from datetime import date

import pytest

from media_vote.badges import (
    BEGIN,
    END,
    BlockError,
    Leaving,
    Texts,
    build_block,
    css_string,
    splice,
)

A, B, C = "a" * 32, "b" * 32, "c" * 32
TEXTS = Texts(label="Bald weg · {date}", label_undated="Bald weg", detail="Weg ab {date} ({site})",
              detail_undated="Bald weg ({site})", date_format="%d.%m.")


def test_block_marks_cards_detail_poster_and_page_of_every_item():
    block = build_block([Leaving((A, B), date(2027, 1, 5))], TEXTS, "vote.example")
    assert block.startswith(BEGIN) and block.endswith(END)
    for i in (A, B):
        assert f'.card[data-id="{i}"] .cardScalable::after' in block
        assert f'.detailImageContainer .cardImageContainer[style*="{i}"]::after' in block
        assert f'.itemDetailPage:has(.btnUserRating[data-id="{i}"]) .detailSection::before' in block
    assert 'content: "Bald weg · 05.01.";' in block
    assert 'content: "Weg ab 05.01. (vote.example)";' in block


def test_undated_titles_and_groups_by_text():
    block = build_block([Leaving((A,), date(2027, 1, 5)), Leaving((B,), date(2027, 1, 5)), Leaving((C,), None)],
                        TEXTS, "x")
    rule = block.split('content: "Bald weg · 05.01.";')[0].rsplit("}", 1)[1]
    assert f'data-id="{A}"' in rule and f'data-id="{B}"' in rule and C not in rule
    assert block.count('content: "Bald weg · 05.01.";') == 1  # one rule for both titles of that day
    assert 'content: "Bald weg";' in block and 'content: "Bald weg (x)";' in block


def test_has_rules_stand_alone():
    """A browser without :has() drops a whole rule whose selector list contains it: keep :has()
    out of the label rules."""
    block = build_block([Leaving((A, B), date(2027, 1, 5))], TEXTS, "x")
    for line in block.split("}"):
        if ":has(" in line:
            assert ".cardScalable" not in line and ".cardImageContainer" not in line


def test_nothing_to_mark_is_an_empty_block_and_bad_ids_are_dropped():
    assert build_block([], TEXTS, "x") == ""
    assert build_block([Leaving(("not-an-id", 'a"]{}x' + "a" * 27), None)], TEXTS, "x") == ""
    assert build_block([Leaving(("a" * 32 + "\n",), None)], TEXTS, "x") == ""
    block = build_block([Leaving(("ABC", A), None)], TEXTS, "x")
    assert "ABC" not in block and A in block


def test_block_is_deterministic():
    t = [Leaving((B, A), date(2027, 1, 6)), Leaving((C,), date(2027, 1, 5))]
    assert build_block(t, TEXTS, "x") == build_block(list(reversed(t)), TEXTS, "x")


def test_texts_are_escaped_as_css_strings():
    assert css_string('a"b\\c') == '"a\\22 b\\5c c"'
    assert css_string("x</style>y") == '"x\\3c \\2f style>y"'
    # a text can't spell a comment, so it can never fake one of the block's markers
    assert "/*" not in css_string("a /* media-vote:leaving-soon:end */ b") and "*/" not in css_string("*/")
    assert css_string("line\nbreak") == '"line\\a break"'
    block = build_block([Leaving((A,), None)], Texts(label_undated='"; } body { display: none'), "x")
    assert 'content: "\\22 ; } body { display: none";' in block and '""' not in block


def test_splice_appends_replaces_and_removes_without_touching_the_rest():
    owner = ".backdrop.with-video { display: none; }"
    one = build_block([Leaving((A,), None)], TEXTS, "x")
    two = build_block([Leaving((A, B), None)], TEXTS, "x")
    css1 = splice(owner, one)
    assert css1 == owner + "\n" + one + "\n"
    css2 = splice(css1 + "/* later rule */\n", two)
    assert css2 == owner + "\n" + two + "\n/* later rule */\n"
    assert splice(css2, "") == owner + "\n/* later rule */\n"
    assert splice(None, one) == one + "\n" and splice(None, "") == "" and splice(owner, "") == owner
    assert splice(splice(owner, one), "") == owner + "\n"


def test_damaged_block_is_refused():
    for css in (BEGIN + " x", "x " + END, END + BEGIN, BEGIN + END + BEGIN + END):
        with pytest.raises(BlockError):
            splice(css, "")
