import publish


def test_count_check_all_match():
    counts = {"a": {"table": "A", "pulled": 3, "in_model": 3}, "b": {"table": "B", "pulled": 5, "in_model": 5}}
    assert publish.count_check(counts).endswith("2 of 2 match.")


def test_count_check_names_the_tables_that_differ():
    counts = {"a": {"table": "A", "pulled": 3, "in_model": 3}, "b": {"table": "B", "pulled": 1004, "in_model": 1005}}
    text = publish.count_check(counts)
    assert "1 of 2 match" in text and "`b` 1,004 pulled vs 1,005 in the model" in text and "`a`" not in text


def test_refresh_header_pattern():
    assert publish.REFRESH_HEADER.match("10/1/2026 11:41:37 AM")
    assert not publish.REFRESH_HEADER.match("Total Applications")


def test_fiscal_year_starts_in_october():
    import pandas as pd
    fy = publish.fiscal_year(pd.Series(["2019-09-30", "2019-10-01", "2026-09-30T00:00:00"]))
    assert list(fy) == [2019, 2020, 2026]


def test_column_notes_report_counts_from_the_data():
    import pandas as pd
    u = pd.DataFrame({
        "Direct Hire Indicator": ["false"] * 4,
        "Announcement Number": ["A", "A", "B", "C"],
        "Announcement Status": ["Closed", "Closed", "Removed", "Open"],
    })
    text = publish.column_notes(u, 7)
    assert "`false` on all 4 rows" in text and "7 announcements" in text
    assert "2 rows" in text and "Closed 2, Removed 1, Open 1" in text


CARD = """| Table | Rows | Columns |
|---|---|---|
| `big` | 1,000 | 2 |
| `small` | 3 | 2 |
| `gone` | 500 | 4 |
"""


def test_shrink_problems():
    import pandas as pd
    t = lambda n: pd.DataFrame({"x": range(n)})  # noqa: E731
    assert publish.shrink_problems(CARD, {"big": t(900), "small": t(2), "gone": t(500)}) == []
    p = publish.shrink_problems(CARD, {"big": t(799), "small": t(0), "new": t(5)})
    assert p == ["small: 0 rows", "gone: in the current dataset (500 rows) but not in this pull",
                 "big: 799 rows, down from 1,000"]
    assert publish.shrink_problems(None, {"a": t(1)}) == []


def test_card_row_pattern_reads_the_generated_card():
    import pandas as pd
    tables = {"usas_source": pd.DataFrame({"Announcement Open Date": ["2020-01-01"], "USAJOBS Control Number": ["1"],
                                           "Direct Hire Indicator": ["false"], "Announcement Status": ["Open"],
                                           "Announcement Number": ["A"]}),
              "announcement_fact": pd.DataFrame({"USAJOBS Control Number": ["1", "2"]})}
    c = publish.card(tables, "x", {})
    assert dict(publish.CARD_ROW.findall(c)) == {"usas_source": "1", "announcement_fact": "2"}


def test_hf_retry():
    from types import SimpleNamespace

    class HTTPError(Exception):
        def __init__(self, status):
            self.response = SimpleNamespace(status_code=status)
    calls = []

    def fn(status):
        calls.append(status)
        if len(calls) < 3:
            raise HTTPError(status)
        return "ok"
    assert publish.hf_retry(fn, 503, wait=0) == "ok" and len(calls) == 3
    calls.clear()
    try:
        publish.hf_retry(fn, 401, wait=0)
        raise AssertionError("401 should not be retried")
    except HTTPError:
        assert len(calls) == 1
    calls.clear()
    try:
        publish.hf_retry(fn, 429, tries=2, wait=0)
        raise AssertionError("should give up after 2 tries")
    except HTTPError:
        assert len(calls) == 2

if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print(f"{len(tests)} passed")
