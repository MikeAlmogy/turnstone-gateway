"""Clipping a notification: cut on a boundary and say how much is missing.

Found live on 2026-11-16: a finished-session message ended "...to see wh" -- mid-word, with no
hint that most of the answer was gone.
"""
from turnstone_gateway.notifications import clip


def test_short_text_is_left_alone():
    assert clip("hello", 100) == "hello"
    assert clip("hello", 0) == "hello"


def test_it_cuts_at_the_end_of_a_sentence():
    text = ("The infra probe hit a 400 from the backend. That is itself a data point. "
            "Retrying with a much shorter prompt to see whether the length is the problem.")
    out = clip(text, 100)
    assert out.startswith("The infra probe hit a 400 from the backend.")
    assert "That is" not in out or out.index("data point.") < out.index("[+")
    assert out.endswith("]") and "more characters" in out


def test_it_never_stops_in_the_middle_of_a_word():
    text = "word " * 200
    out = clip(text, 200)
    kept = out.split(" [+")[0]
    assert kept.endswith("word")


def test_it_says_how_much_is_missing():
    text = "a. " + "x" * 2000
    out = clip(text, 200)
    assert "more characters]" in out
    missing = int(out.split("[+")[1].split(" ")[0].replace(",", ""))
    kept = out.split(" [+")[0]
    assert missing == len(text) - len(kept)


def test_the_result_never_grows_past_the_limit():
    text = "sentence. " * 500
    for limit in (64, 100, 400, 1200):
        assert len(clip(text, limit)) <= limit, limit


def test_a_tiny_limit_keeps_the_old_short_form():
    """Under ~64 characters there is no room to explain, so do not try."""
    out = clip("x" * 500, 20)
    assert len(out) == 20 and out.endswith("...")


def test_a_number_is_grouped_so_it_can_be_read_at_a_glance():
    out = clip("a. " + "x" * 5000, 200)
    assert "," in out.split("[+")[1]
