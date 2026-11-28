"""Calorie estimates: pure functions, no database."""
import pytest

from tracker import health_calc as hc


def test_bmr_mifflin_st_jeor_male_and_female():
    m = hc.estimate_bmr(80, 180, 30, 'male')
    assert m['kcal'] == pytest.approx(10 * 80 + 6.25 * 180 - 5 * 30 + 5)    # 1780
    assert m['basis'] == 'profile'
    f = hc.estimate_bmr(60, 165, 40, 'female')
    assert f['kcal'] == pytest.approx(10 * 60 + 6.25 * 165 - 5 * 40 - 161, abs=0.1)
    assert f['basis'] == 'profile'


def test_bmr_defaults_when_nothing_is_known():
    r = hc.estimate_bmr()
    assert r['basis'] == 'default'
    assert r['weight_kg'] == hc.DEFAULT_WEIGHT_KG
    # 70 kg, 170 cm, 35 y, sex-neutral
    assert r['kcal'] == pytest.approx(700 + 1062.5 - 175 - 78, abs=0.1)


def test_bmr_unknown_sex_is_between_the_two():
    lo = hc.estimate_bmr(70, 170, 35, 'female')['kcal']
    hi = hc.estimate_bmr(70, 170, 35, 'male')['kcal']
    mid = hc.estimate_bmr(70, 170, 35, None)
    assert lo < mid['kcal'] < hi
    assert mid['basis'] == 'mixed'          # three of four given


def test_bmr_ignores_implausible_values_and_junk():
    r = hc.estimate_bmr('abc', 5, 400, 'robot')
    assert r['basis'] == 'default'
    assert r['weight_kg'] == hc.DEFAULT_WEIGHT_KG


def test_bmr_sex_aliases():
    assert hc.estimate_bmr(70, 170, 35, 'M')['kcal'] == hc.estimate_bmr(70, 170, 35, 'male')['kcal']
    assert hc.estimate_bmr(70, 170, 35, 'F')['kcal'] == hc.estimate_bmr(70, 170, 35, 'female')['kcal']


def test_met_is_graded_by_speed_for_walk_run_ride():
    assert hc.met_for('walk', 4.0) == 3.5
    assert hc.met_for('walk', 6.0) == 5.0
    assert hc.met_for('run', 10.0) == 11.0
    assert hc.met_for('ride', 20.0) == 8.0
    assert hc.met_for('ride', 40.0) == 12.0


def test_met_falls_back_without_speed_and_for_other_kinds():
    assert hc.met_for('walk', None) == 3.5
    assert hc.met_for('walk', 0) == 3.5
    assert hc.met_for('hike', 5) == 6.0
    assert hc.met_for('row') == 7.0
    assert hc.met_for('skydiving') == 4.0


def test_activity_kcal_is_net_of_rest():
    # 1 hour of 8.0 MET cycling at 70 kg: (8 - 1) * 70 = 490 above rest.
    assert hc.estimate_activity_kcal('ride', 3600, 70, 20.0) == 490.0
    # half the time, half the energy
    assert hc.estimate_activity_kcal('ride', 1800, 70, 20.0) == 245.0
    # default weight when none is given
    assert hc.estimate_activity_kcal('ride', 3600, None, 20.0) == 490.0


def test_activity_kcal_needs_a_duration():
    assert hc.estimate_activity_kcal('run', 0) is None
    assert hc.estimate_activity_kcal('run', None) is None
    assert hc.estimate_activity_kcal('run', -10) is None


def test_steps_to_kcal():
    assert hc.steps_to_active_kcal(10000, 70) == pytest.approx(350.0)
    assert hc.steps_to_active_kcal(10000, 100) == pytest.approx(500.0)
    assert hc.steps_to_active_kcal(0) is None
    assert hc.steps_to_active_kcal(None) is None


def test_daily_burn_prefers_recorded_active_calories():
    r = hc.estimate_daily_burn(1500, active_recorded_kcal=400, workouts_kcal=900, steps=20000)
    assert r['active_source'] == 'recorded'
    assert r['active_kcal'] == 400
    assert r['bmr_kcal'] == 1500
    assert r['total_kcal'] == 1900
    assert r['estimated'] is True


def test_daily_burn_takes_the_larger_of_workouts_and_steps_not_the_sum():
    # steps: 8000 * 0.0005 * 70 = 280
    r = hc.estimate_daily_burn(1500, workouts_kcal=500, steps=8000, weight_kg=70)
    assert r['active_source'] == 'workouts' and r['active_kcal'] == 500
    r = hc.estimate_daily_burn(1500, workouts_kcal=100, steps=8000, weight_kg=70)
    assert r['active_source'] == 'steps' and r['active_kcal'] == 280
    assert r['total_kcal'] == 1780


def test_daily_burn_with_no_activity_is_just_the_resting_estimate():
    r = hc.estimate_daily_burn(1500)
    assert r == {'bmr_kcal': 1500, 'active_kcal': 0, 'active_source': 'none',
                 'total_kcal': 1500, 'total_source': 'estimated', 'estimated': True}


def test_daily_burn_prorates_the_resting_part_for_a_day_in_progress():
    r = hc.estimate_daily_burn(1600, steps=4000, weight_kg=70, day_fraction=0.25)
    assert r['bmr_kcal'] == 400
    assert r['active_kcal'] == 140
    assert r['total_kcal'] == 540


def test_daily_burn_clamps_a_bad_fraction_and_ignores_zero_recorded():
    assert hc.estimate_daily_burn(1000, day_fraction=5)['bmr_kcal'] == 1000
    assert hc.estimate_daily_burn(1000, day_fraction=-1)['bmr_kcal'] == 0
    r = hc.estimate_daily_burn(1000, active_recorded_kcal=0, steps=1000, weight_kg=70)
    assert r['active_source'] == 'steps'


def test_a_recorded_total_is_the_total_and_is_never_added_to():
    # Health Connect's total already contains the resting burn.
    r = hc.estimate_daily_burn(1500, active_recorded_kcal=400, steps=9000, total_recorded_kcal=2300)
    assert r['total_kcal'] == 2300
    assert r['total_source'] == 'recorded' and r['estimated'] is False
    assert r['active_kcal'] == 400 and r['bmr_kcal'] == 1900


def test_recorded_total_without_any_active_figure():
    r = hc.estimate_daily_burn(1500, total_recorded_kcal=1800)
    assert (r['total_kcal'], r['bmr_kcal'], r['active_kcal']) == (1800, 1800, 0)


def test_recorded_total_smaller_than_the_active_guess_stays_consistent():
    r = hc.estimate_daily_burn(1500, steps=100000, weight_kg=70, total_recorded_kcal=1000)
    assert r['total_kcal'] == 1000 and r['active_kcal'] <= 1000 and r['bmr_kcal'] >= 0
    assert r['bmr_kcal'] + r['active_kcal'] == 1000


def test_zero_recorded_total_is_ignored():
    assert hc.estimate_daily_burn(1500, total_recorded_kcal=0)['total_source'] == 'estimated'
