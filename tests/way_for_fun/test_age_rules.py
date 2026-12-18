"""年齡段、年齡規則表的完整性，以及套用規則算出來的適合度。"""

from __future__ import annotations

import re

import pytest

from apps.way_for_fun import age, age_rules, categories, suitability


BAND_KEYS = "".join(b.key for b in age.BANDS)


@pytest.mark.parametrize("months, band", [
    (0, "A"), (3, "A"), (4, "B"), (5, "B"), (6, "C"), (11, "C"), (12, "D"), (23, "D"),
    (24, "E"), (35, "E"), (36, "F"), (59, "F"), (60, "G"), (83, "G"),
])
def test_band_boundaries(months, band):
    assert age.band_for(months).key == band


@pytest.mark.parametrize("value", [-1, 84, 6.0, 5.5, True, "6", None])
def test_only_whole_months_in_range_are_ages(value):
    assert not age.valid_months(value)
    with pytest.raises(ValueError):
        age.band_for(value)


def test_age_text():
    assert age.describe(0) == "0 個月"
    assert age.describe(11) == "11 個月"
    assert age.describe(12) == "1 歲"
    assert age.describe(27) == "2 歲 3 個月"


def test_bands_cover_every_month_once():
    covered = [m for b in age.BANDS for m in range(b.first_month, b.last_month + 1)]
    assert covered == list(range(age.MAX_MONTHS + 1))


def test_every_category_has_a_score_and_exactly_one_reason_per_band():
    assert set(age_rules.SCORES) == set(categories.CATEGORIES)
    for category, scores in age_rules.SCORES.items():
        assert len(scores) == len(age.BANDS) and all(s in (0, 1, 2, 3) for s in scores), category
        bands = "".join(b for b, _ in age_rules.REASONS[category])
        assert sorted(bands) == sorted(BAND_KEYS), category
        assert all(text.strip() for _, text in age_rules.REASONS[category])


def test_scores_match_the_spec_table_for_a_few_rows():
    assert age_rules.SCORES["parent_child_center"] == (1, 2, 3, 3, 3, 3, 2)
    assert age_rules.SCORES["beach"] == (0, 0, 1, 2, 2, 3, 3)
    assert age_rules.SCORES["other"] == (1,) * 7


def test_every_tag_has_a_source_and_a_valid_level_and_month_range():
    for rule in age_rules.TAG_RULES:
        assert rule.source.strip() and rule.text.strip()
        assert rule.level in ("block", "warn", "info")
        assert 0 <= rule.first_month <= rule.last_month <= age.MAX_MONTHS
        if rule.categories is not None:
            assert rule.categories <= set(categories.CATEGORIES)
    # block 只用在有權威依據的情況（目前只有 6 個月以下的日曬）。
    assert {r.code for r in age_rules.TAG_RULES if r.level == "block"} == {"SUN_U6M"}


def test_rules_with_the_same_code_do_not_overlap_in_age():
    by_code: dict[str, list] = {}
    for rule in age_rules.TAG_RULES:
        by_code.setdefault((rule.code, rule.categories, rule.settings), []).append(rule)
    for rules in by_code.values():
        months = [m for r in rules for m in range(r.first_month, r.last_month + 1)]
        assert len(months) == len(set(months))


def test_facility_weights_sum_to_one_for_every_band():
    for band in BAND_KEYS:
        weights = age_rules.facility_weights(band)
        assert abs(sum(weights.values()) - 1.0) < 1e-9
        assert set(weights) <= set(age_rules.FACILITY_LABELS)
    assert sorted("".join(age_rules.FACILITY_WEIGHTS)) == sorted(BAND_KEYS)


def test_rule_version_is_a_date():
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}(\.\d+)?", age_rules.RULE_VERSION)


def test_beach_is_blocked_under_six_months_and_allowed_after():
    young = suitability.assess("beach", "outdoor", 5)
    assert young.blocked and young.score == 0 and young.label == "不建議"
    assert young.tags[0].code == "SUN_U6M" and young.tags[0].level == "block"
    older = suitability.assess("beach", "outdoor", 6)
    assert not older.blocked and older.score == 1
    codes = {t.code for t in older.tags}
    assert {"HEAT_MIDDAY", "SUNSCREEN_6M"} <= codes and "SUN_U6M" not in codes


def test_outdoor_tags_change_with_age():
    baby = {t.code: t for t in suitability.assess("park", "outdoor", 3).tags}
    assert baby["HEAT_MIDDAY"].planner_effect["avoid_outdoor"] == ("10:00", "16:00")
    assert "不建議擦防曬" in baby["SUNSCREEN_6M"].text
    assert "2 個月以下" not in baby["REPELLENT"].text
    newborn = {t.code: t for t in suitability.assess("park", "outdoor", 1).tags}
    assert "2 個月以下" in newborn["REPELLENT"].text
    toddler = {t.code: t for t in suitability.assess("park", "outdoor", 18).tags}
    assert toddler["HEAT_MIDDAY"].planner_effect["avoid_outdoor"] == ("10:00", "14:00")


def test_tags_are_ordered_block_warn_info():
    tags = suitability.assess("water_park", "outdoor", 3).tags
    levels = [t.level for t in tags]
    assert levels == sorted(levels, key={"block": 0, "warn": 1, "info": 2}.get)


def test_parent_child_center_for_a_baby():
    a = suitability.assess("parent_child_center", "indoor", 8)
    assert a.score == 3 and a.reason == "可以爬、可以一起玩，室內有冷氣"
    assert "CROWD_U5" in {t.code for t in a.tags}
    nursing = next(f for f in a.facilities if f.key == "nursing_room")
    assert nursing.status == "presumed" and "推定" in nursing.note
    assert a.facility_score == pytest.approx(0.30 * 0.5)


def test_venue_age_limit_blocks_and_explains():
    facts = {"ages": {"min_months": 24, "max_months": 83}}
    a = suitability.assess("parent_child_center", "indoor", 12, facts)
    assert a.blocked and a.score == 0
    assert a.reason == "場館寫明服務 2 歲到 6 歲 11 個月的孩子"
    ok = suitability.assess("parent_child_center", "indoor", 30, facts)
    assert not ok.blocked
    under_six = suitability.assess("parent_child_center", "indoor", 83, {"ages": {"min_months": 0, "max_months": 83}})
    assert not under_six.blocked
    too_old = suitability.assess("parent_child_center", "indoor", 40, {"ages": {"min_months": 0, "max_months": 35}})
    assert too_old.reason == "場館寫明服務未滿 3 歲的孩子"
    open_ended = {"ages": {"min_months": 36, "max_months": age_rules.VENUE_AGE_NO_MAX}}
    assert suitability.assess("museum", "indoor", 12, open_ended).reason == "場館寫明服務 3 歲以上的孩子"
    assert not suitability.assess("museum", "indoor", 50, open_ended).blocked


def test_known_facilities_score_and_presumptions():
    a = suitability.assess("museum", "indoor", 6, {"facilities": ["family_toilet", "elevator", "parking"]})
    statuses = {f.key: f.status for f in a.facilities}
    assert statuses == {"family_toilet": "yes", "elevator": "yes", "parking": "yes", "nursing_room": "presumed"}
    assert a.facility_score == pytest.approx(0.20 + 0.10 + 0.30 * 0.5)
    park = suitability.assess("amusement_park", "outdoor", 40, {"classes": ["觀光遊樂業類"]})
    assert {f.key: f.status for f in park.facilities} == {"family_toilet": "presumed"}
    google = suitability.assess("park", "outdoor", 6, {}, extra_facilities=("accessible_route",))
    assert google.facility_score == pytest.approx(0.15)


def test_unknown_category_is_other_with_a_neutral_score():
    a = suitability.assess("no-such-category", "mixed", 10)
    assert a.score == 1 and not a.category_known and a.judgment
    assert "類別不明" in a.reason
