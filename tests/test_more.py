"""Cases added after the first mutation run showed which planted bugs no test noticed."""
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from oulad import access
from tests.helpers import build, mem_lake, rows, sp_key

ROOT = Path(__file__).resolve().parent.parent


def feat(con, cutoff, student):
    k = sp_key(con, "2013J", student)
    cur = con.execute(f"select * from gold.features_early_warning where cutoff_day = {cutoff} and sp_key = '{k}'")
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, cur.fetchall()[0]))


def test_active_days_counts_days_not_material_days():
    # student 3 opens a second material on day 5: still two active days (5 and 6) in week 0
    con = build(mem_lake(bad=False, extra={"studentVle": [("AAA", "2013J", "3", "100", "5", "9")]}))
    k = sp_key(con, "2013J", 3)
    assert rows(con, f"select active_days, sites_visited, clicks from gold.fact_student_week where sp_key = '{k}'") == [(2, 2, 13)]
    assert rows(con, f"select activity_type, active_days from gold.fact_engagement_weekly where sp_key = '{k}' order by 1") == \
        [("forumng", 2), ("resource", 1)]


def test_submission_on_the_due_day_is_not_late():
    # student 3 hands in assessment 12 on day 20, its due day
    con = build(mem_lake(bad=False, extra={"studentAssessment": [("12", "3", "20", "0", "50")]}), [28])
    f = feat(con, 28, 3)
    assert (f["n_submitted"], f["n_late"], f["avg_days_late"]) == (2, 1, 1.0)
    assert rows(con, "select days_late from gold.fact_assessment where assessment_key = 12 and score = 50") == [(0,)]


def test_volume_check_flags_a_week_it_cannot_compare():
    from oulad import contracts as dq
    rule = dq.load_contracts()["volume"]
    ledger = [{"source": "studentVle", "batch_week": w, "rows": 0} for w in range(6, 10)]
    out = dq.volume_check(ledger + [{"source": "studentVle", "batch_week": 10, "rows": 100}], 10, rule)
    assert out[0]["observed"] == "n/a" and not out[0]["passed"]       # nothing to compare with is not a pass


def test_paired_bootstrap_resamples_both_scores_together():
    from oulad.analytics import metrics as M
    rng = np.random.default_rng(11)
    y = rng.integers(0, 2, 500)
    b = 0.3 * y + rng.normal(0, 1, 500)
    a = b + 0.2 * y                      # a small, consistent improvement on the same students
    r = M.paired_bootstrap(M.average_precision, y, a, b, 200, 3)
    assert r["difference"] > 0 and r["ci_low"] > 0 and r["ci_high"] - r["ci_low"] < 0.08
    same = M.paired_bootstrap(M.average_precision, y, b, b, 50, 3)
    assert same["ci_low"] == same["ci_high"] == 0.0 and same["share_of_resamples_above_zero"] == 0.0


def test_first_reason_is_the_largest_positive_contribution():
    from oulad.analytics import model
    from tests.test_analytics import synthetic
    df = model.prepare(synthetic())
    train, test, _ = model.split(df)
    lin = model.Linear().fit(model.design(train), train["at_risk"])
    x = model.design(test).head(40)
    holds = lin.wording_holds(x)
    assert (~holds & (lin.contributions(x) > 0)).any().any()      # some parts do point against their wording
    contrib = lin.contributions(x).where(holds, 0.0)
    reasons = lin.reasons(x)
    for i in range(len(x)):
        row = contrib.iloc[i]
        top = row.idxmax()
        assert row[top] > 0
        base = top[: -len("_missing")] if top.endswith("_missing") else top
        v = x.iloc[i][base]
        want = model.REASONS[base + "_missing"] if (top.endswith("_missing") or v != v) else model.REASONS[top].format(v=float(v))
        assert reasons[i][0] == want, (i, top)
        assert len(reasons[i]) == min(3, int((row > 0).sum()))


def test_no_reason_contradicts_the_student():
    """An overlapping input can carry a coefficient of the opposite sign; its sentence would then be false."""
    from oulad.analytics import model
    x = pd.DataFrame({c: [1.0, 1.0] for c in model.FEATURES}).assign(clicks_quiz=[500.0, 2.0], n_missed=[0.0, 2.0],
                                                                     avg_score=[51.0, np.nan], avg_days_late=[0.0, 0.0])
    lin = model.Linear().fit(x, [0, 1])
    lin.model.coef_ = np.zeros((1, len(lin.columns)))
    for c, w in {"clicks_quiz": 1.0, "n_missed": -1.0, "avg_score_missing": -1.0}.items():
        lin.model.coef_[0][lin.columns.index(c)] = w
    assert (lin.contributions(x).iloc[0] > 0).sum() == 3 and lin.reasons(x) == [[], []]
    lin.model.coef_ = -lin.model.coef_                              # signs that agree with the wording
    assert lin.reasons(x)[0] == [] and set(lin.reasons(x)[1]) == {
        "little use of quizzes (2 clicks)", "2 assessment(s) due but not submitted", "no assessment score yet"}


def test_committed_reasons_agree_with_the_columns_beside_them():
    s = pd.read_csv(ROOT / "dashboard" / "data" / "student_snapshot.csv", keep_default_na=False)
    for k in ("Reason1", "Reason2", "Reason3"):
        assert not (s[k].eq("no assessment score yet") & s["AvgScore"].ne("")).any()
        assert not s[k].str.startswith("0 assessment(s)").any()
        for text, col in ((r"^(\d+) assessment\(s\) due but not submitted", "AssessmentsMissed"),
                          (r"^little activity in the last two weeks \((\d+)", "ClicksLast2w")):
            v = s[k].str.extract(text)[0].dropna().astype(int)
            assert (v == s.loc[v.index, col]).all()


def test_models_train_only_on_results_that_were_out():
    from oulad.analytics import model
    from tests.test_analytics import synthetic
    df = synthetic()
    late = df["code_presentation"].eq("2013J")
    df.loc[df.index[late][::2], "code_presentation"] = "2013B"
    df.loc[df.index[df["code_presentation"].eq("2014J")][::2], "code_presentation"] = "2014B"
    res = model.known_in_time(df, 28, n_boot=5)
    assert res["2014B"]["trained_on"] == ["2013B"] and res["2014J"]["trained_on"] == ["2013B", "2013J"]
    for intake, known in (("2014B", ["2013B"]), ("2014J", ["2013B", "2013J"])):
        test = df[df["code_presentation"].eq(intake)]
        want = df["code_presentation"].isin(known) & ~df["student_key"].isin(test["student_key"]) & df["cutoff_day"].eq(28)
        assert res[intake]["train_rows"] == want.sum() > 0
    flipped = df.copy()                                             # results that were not out must not matter
    flipped.loc[flipped["code_presentation"].eq("2013J"), "at_risk"] = 1 - flipped["at_risk"]
    again = model.known_in_time(flipped, 28, n_boot=5)
    assert again["2014B"]["models"] == res["2014B"]["models"] and again["2014J"]["models"] != res["2014J"]["models"]
    more = model.known_in_time(df, 28, n_boot=5, training=model.WITH_FEBRUARY_2014)["2014J"]
    assert more["trained_on"] == ["2013B", "2013J", "2014B"] and more["train_rows"] > res["2014J"]["train_rows"]


def test_withdrawal_extract_withholds_small_counts():
    """The dashboard's withdrawal table, built from a hand-made class of 20 of whom 6 leave on day 10."""
    from oulad.lake import MemLake
    from scripts.export_dashboard import WITHDRAWAL_SQL
    con = MemLake().con
    con.execute("create table gold.dim_week as select cast(w as integer) as week_index, 7 * w as day_from, 7 * w + 6 as day_to "
                "from range(-5, 40) t(w)")
    con.execute("create table gold.dim_student_presentation as "
                "select 'M1' as mp_key, case when i < 6 then 10 when i = 6 then 20 when i = 19 then -3 end as date_unregistration "
                "from range(21) t(i)")
    got = {w: (n, left) for _, w, n, left in con.execute(WITHDRAWAL_SQL).fetchall()}
    assert len(got) == 34 and got[0] == (None, None)        # nobody has left yet in week 0: withheld, not zero
    assert got[1] == (20, 6)                                # the student who left before day 0 is not followed
    assert got[2] == got[33] == (20, 7)
    # 20 followed, 17 leave by day 10: only 3 remain, so the cell is withheld
    con.execute("create or replace table gold.dim_student_presentation as "
                "select 'M1' as mp_key, case when i < 17 then 10 end as date_unregistration from range(20) t(i)")
    assert all(n is None and left is None for _, w, n, left in con.execute(WITHDRAWAL_SQL).fetchall() if w >= 1)


def test_cohort_median_is_taken_within_one_cutoff():
    # at day 28 the class has clicks 24, 4, 0, 0 -> median 2; pooled over cut-offs the median would be 4
    con = build(mem_lake(bad=False), [7, 14, 28])
    assert feat(con, 28, 1)["clicks_vs_cohort_median"] == 12.0
    assert feat(con, 28, 3)["clicks_vs_cohort_median"] == 2.0 and feat(con, 7, 2)["clicks_vs_cohort_median"] == pytest.approx(10 / 6.5)
