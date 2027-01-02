import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "research", "chapter1"))
import chapter1_rebuild as c


def day_series(start, step, n=375, wobble=0.0, every=7, rng=0.05):
    """{minute: (o, h, l, c)}: a move of `step` a minute, with an up-tick of `wobble` every `every` minutes."""
    out, p = {}, start
    for m in range(n):
        q = p + (wobble if m % every == 0 else step)
        out[m] = (p, max(p, q) + rng, min(p, q) - rng, q)
        p = q
    return out


def test_a_steady_crash_passes_chapter1_and_a_flat_day_does_not():
    days = {"2026-10-05": day_series(1000, 0.0, wobble=0.5), "2026-10-06": day_series(1000, 0.0, wobble=0.5)}
    crash = dict(days, **{"2026-10-07": {**day_series(1000, 0.0, 180, wobble=0.5),
                                          **{180 + k: v for k, v in day_series(1000, -1.0, 195, 0.5, 4, 1.0).items()}}})
    assert c.scan_stock(days, ["2026-10-06"]) == []
    hits = c.scan_stock(crash, ["2026-10-07"])
    assert hits and all(t > 180 for _, t in hits)          # only once the fall is under way


def crash_days(scale=1.0):
    d = {"2026-10-05": day_series(1000, 0.0, wobble=0.5), "2026-10-06": day_series(1000, 0.0, wobble=0.5),
         "2026-10-07": {**day_series(1000, 0.0, 180, wobble=0.5),
                        **{180 + k: v for k, v in day_series(1000, -1.0, 195, 0.5, 4, 1.0).items()}}}
    return {k: {m: tuple(x * scale for x in v) for m, v in dd.items()} for k, dd in d.items()}


def test_price_rule_uses_the_previous_days_close():
    assert c.scan_stock(crash_days(1.0), ["2026-10-07"])         # yesterday's close 1000: passes
    assert c.scan_stock(crash_days(2.5), ["2026-10-07"]) == []   # same shape at 2500: not between 200 and 2000
    assert c.scan_stock(crash_days(0.15), ["2026-10-07"]) == []  # 150: below 200


def test_chartink_layout_and_check(tmp_path):
    assert c.chartink_time("2027-01-01", 12) == "01-01-2027 9:27 am"
    assert c.chartink_time("2027-01-01", 285) == "01-01-2027 2:00 pm"
    p = tmp_path / "ref.csv"
    p.write_text('"Date","Symbol"\n"01-01-2027 9:27 am","AAA"\n"01-01-2027 9:30 am","BBB"\n')
    ref = c.read_chartink(str(p))
    best = c.check([("2027-01-01", 12, "AAA"), ("2027-01-01", 15, "CCC")], ref, {"2027-01-01"}, out=lambda s: None)
    assert best[:4] == (0, 1, 1, 1)                          # shift 0: 1 match, 1 extra, 1 missed
