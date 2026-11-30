from cli import _day_ranges


def test_day_ranges_newest_first_and_cover_range():
    s, e = 1795969500, 1796055900  # Nov 29 16:25 -> Nov 30 16:25 UTC
    r = _day_ranges(s, e)
    assert r == [(1796083200 - 86400, e), (s, 1796083200 - 86400)]
    assert r[-1][0] == s and r[0][1] == e
