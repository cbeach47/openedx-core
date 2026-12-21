"""Tests for import_competency_criteria_for_course, into a course run with and without existing criteria."""
import inspect
import json
import logging
from collections import Counter

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction

import openedx_learning.applets.cbe.api as cbe_api
from openedx_catalog.models import CourseRun
from openedx_learning.api import (
    associate_competency_criterion,
    bulk_update_competency_criteria,
    delete_or_archive_competency_criterion,
    export_competency_criteria_for_course,
    import_competency_criteria_for_course,
)
from openedx_learning.applets.cbe.api import _create_leaf_group
from openedx_learning.models import (
    CompetencyCriteriaGroup,
    CompetencyCriterion,
    CompetencyRuleProfile,
    CompetencyTaxonomy,
    MasteryStatus,
    StudentCompetencyCriteriaGroupStatus,
    StudentCompetencyCriterionStatus,
)
from openedx_tagging.models import ObjectTag, Tag, Taxonomy

from .utils import make_course_run, make_leaf_criterion, make_skill_family, usage_key

pytestmark = pytest.mark.django_db

PROFILE_80 = {"op": "gte", "scale": "percent", "value": 0.8}


@pytest.fixture(name="tag")
def _tag(competency_taxonomy: CompetencyTaxonomy) -> Tag:
    """The competency's Tag, with the external id the file names it by."""
    return Tag.objects.create(taxonomy=competency_taxonomy, value="Writing Poetry", external_id="writing-poetry")


@pytest.fixture(name="other_tag")
def _other_tag() -> Tag:
    """A Tag in a second competency taxonomy, for the competency that imports normally."""
    taxonomy = CompetencyTaxonomy.objects.create(name="Reading", export_id="reading-v1")
    return Tag.objects.create(taxonomy=taxonomy, value="Reading", external_id="reading")


def _criterion(block_id, *, payload=None, source="rule_profile", rule_type="Grade", block_type="sequential"):
    payload = PROFILE_80 if payload is None else payload
    return {
        "block_type": block_type, "block_id": block_id,
        "rule": {"source": source, "rule_type": rule_type, "rule_payload": payload},
    }


def _group(*criteria, name="Essays", operator="AND", ordering=0, groups=()):
    return {
        "name": name, "ordering": ordering, "logic_operator": operator,
        "criteria": list(criteria), "groups": list(groups),
    }


def _competency(tag, *groups, criteria=(), root_operator=None, course_operator="AND"):
    return {
        "taxonomy_export_id": tag.taxonomy.export_id,
        "tag_external_id": tag.external_id,
        "tag_value": tag.value,
        "root_logic_operator": root_operator,
        "course_group": _group(*criteria, name="Course", operator=course_operator, groups=groups),
    }


def _file(*competencies) -> bytes:
    return json.dumps({"version": 1, "competencies": list(competencies)}).encode()


def _tag_blocks(tag, run, *block_ids) -> None:
    for block_id in block_ids:
        ObjectTag.objects.create(object_id=usage_key(run, block_id), taxonomy=tag.taxonomy, tag=tag)


def _import(run, *competencies) -> None:
    import_competency_criteria_for_course(run.course_key, _file(*competencies))


def _snapshot_group(group, *, with_ordering):
    """Return the live tree under ``group``: its name, operator, rule block ids, and child groups."""
    criteria = sorted(
        c.object_tag.object_id.rsplit("@", 1)[-1] for c in group.criteria.filter(archived=False)
    )
    children = sorted(
        (_snapshot_group(child, with_ordering=True)
         for child in CompetencyCriteriaGroup.objects.filter(parent=group, archived=False)),
        key=lambda s: (s["ordering"], s["name"], s["criteria"]),
    )
    result = {"name": group.name, "logic_operator": group.logic_operator, "criteria": criteria, "groups": children}
    if with_ordering:
        result["ordering"] = group.ordering
    return result


def _snapshot(tag, run):
    """Return the run's live tree for ``tag``, or None without a live course-level group."""
    group = CompetencyCriteriaGroup.objects.filter(tag=tag, course=run, archived=False).first()
    return None if group is None else _snapshot_group(group, with_ordering=False)


def test_new_course_recreates_groups_and_rules(tag, course_run):
    _tag_blocks(tag, course_run, "s1", "s2", "s3", "s4")
    _import(course_run, _competency(
        tag, _group(_criterion("s1"), _criterion("s2"), name="Essays", operator="AND", ordering=0),
        _group(_criterion("s3"), _criterion("s4"), name="Quizzes", operator="OR", ordering=1),
        root_operator="OR", course_operator="AND",
    ))
    assert _snapshot(tag, course_run) == {
        "name": f"{tag.value} — {course_run.title}", "logic_operator": "AND", "criteria": [], "groups": [
            {"name": "Essays", "ordering": 0, "logic_operator": "AND", "criteria": ["s1", "s2"], "groups": []},
            {"name": "Quizzes", "ordering": 1, "logic_operator": "OR", "criteria": ["s3", "s4"], "groups": []},
        ],
    }
    assert CompetencyCriteriaGroup.objects.get(tag=tag, parent=None).logic_operator == "OR"


def test_import_reuses_the_tags_import_object_tags(tag, course_run):
    _tag_blocks(tag, course_run, "s1", "s2")
    object_tags_before = list(ObjectTag.objects.order_by("pk").values())
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2"))))
    assert list(ObjectTag.objects.order_by("pk").values()) == object_tags_before
    assert [(rule.object_tag_id, rule.object_tag.object_id) for rule in CompetencyCriterion.objects.order_by("pk")] == [
        (row["id"], usage_key(course_run, block_id)) for row, block_id in zip(object_tags_before, ["s1", "s2"])
    ]


@pytest.mark.parametrize("source, file_value, destination_value, expect_profile", [
    ("rule_profile", 0.75, 0.75, True), ("rule_profile", 0.75, 0.8, False),
    ("override", 0.85, 0.75, False), ("override", 0.75, 0.75, True),
])
def test_threshold_follows_the_file(
    source, file_value, destination_value, expect_profile, *, tag, course_run, default_rule_profile,
):
    assert (default_rule_profile.rule_type, default_rule_profile.rule_payload) == ("Grade", PROFILE_80)
    default_rule_profile.rule_payload["value"] = destination_value
    default_rule_profile.save()
    _tag_blocks(tag, course_run, "s1")
    payload = {**PROFILE_80, "value": file_value}
    _import(course_run, _competency(tag, _group(_criterion("s1", payload=payload, source=source))))
    criterion = CompetencyCriteriaGroup.objects.get(tag=tag, name="Essays").criteria.get()
    if expect_profile:
        assert criterion.rule_profile_id == default_rule_profile.id
        assert criterion.rule_type_override is None
        assert criterion.rule_payload_override is None
    else:
        assert criterion.rule_profile_id is None
        assert criterion.rule_type_override == "Grade"
        assert criterion.rule_payload_override == payload


def test_no_applicable_profile_uses_an_override(tag, course_run, default_rule_profile):
    CompetencyRuleProfile.objects.filter(pk=default_rule_profile.pk).update(archived=True, scope_code=None)
    _tag_blocks(tag, course_run, "s1")
    _import(course_run, _competency(tag, _group(_criterion("s1"))))
    criterion = CompetencyCriteriaGroup.objects.get(tag=tag, name="Essays").criteria.get()
    assert criterion.rule_profile_id is None
    assert criterion.rule_type_override == "Grade"
    assert criterion.rule_payload_override == PROFILE_80


@pytest.mark.parametrize("rule_type, payload, reason", [
    ("Grade", {"op": "gt", "scale": "percent", "value": 0.8},
     "[\"The 'op' in a 'Grade' rule_payload must be one of: gte, lte, eq.\"]"),
    ("Attendance", {"value": 3},
     "[\"Rule type 'Attendance' is not supported yet; only 'Grade' has a defined rule_payload shape.\"]"),
])
def test_rejected_override_skips_only_its_rule(rule_type, payload, reason, *, tag, course_run, caplog):
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s1", "s2")
    _import(course_run, _competency(tag, _group(
        _criterion("s1", payload=payload, source="override", rule_type=rule_type), _criterion("s2"),
    )))
    assert _snapshot(tag, course_run)["groups"][0]["criteria"] == ["s2"]
    rule_skips = [
        r.getMessage() for r in caplog.records
        if r.name == "openedx_learning.applets.cbe.api" and r.levelno == logging.INFO
        and r.getMessage().startswith("Skipping the rule")
    ]
    assert rule_skips == [(
        f"Skipping the rule on {usage_key(course_run, 's1')} in a new group of competency {tag.external_id!r}: "
        f"its override is not accepted here: {reason}"
    )]


def _skipped_case(case, tag, course_run, competency_taxonomy):
    """Return (competency entry, the skipped Tag or None) for ``case``, after setting up its destination."""
    if case == "no_taxonomy":
        return {**_competency(tag, _group(_criterion("s1"))), "taxonomy_export_id": "nope"}, None
    if case == "plain_taxonomy":
        plain = Taxonomy.objects.create(name="Plain", export_id="plain-v1")
        plain_tag = Tag.objects.create(taxonomy=plain, value="Plain", external_id="plain")
        _tag_blocks(plain_tag, course_run, "s1")
        return _competency(plain_tag, _group(_criterion("s1"))), plain_tag
    if case == "no_tag":
        return {**_competency(tag, _group(_criterion("s1"))), "tag_external_id": "missing"}, None
    if case == "archived_tag":
        _tag_blocks(tag, course_run, "s1")
        Tag.objects.filter(pk=tag.pk).update(archived=True)
        return _competency(tag, _group(_criterion("s1"))), tag
    if case == "archived_taxonomy":
        _tag_blocks(tag, course_run, "s1")
        Taxonomy.objects.filter(pk=competency_taxonomy.pk).update(archived=True)
        return _competency(tag, _group(_criterion("s1"))), tag
    if case == "free_text":
        free = CompetencyTaxonomy.objects.create(name="Free", export_id="free-v1", allow_free_text=True)
        free_tag = Tag.objects.create(taxonomy=free, value="Free", external_id="free")
        return _competency(free_tag, _group(_criterion("s1"))), free_tag
    raise AssertionError(case)


@pytest.mark.parametrize("case", [
    "no_taxonomy", "plain_taxonomy", "no_tag", "archived_tag", "archived_taxonomy",
    "free_text", "relative_has_live_rule", "listed_twice",
])
def test_competency_the_destination_cannot_take_is_skipped(
    case, *, tag, other_tag, course_run, competency_taxonomy, default_rule_profile, caplog,
):
    caplog.set_level(logging.INFO)
    _tag_blocks(other_tag, course_run, "o1")
    entries: list[dict]
    relative = None
    if case == "relative_has_live_rule":
        _, parent, child, _ = make_skill_family(competency_taxonomy)
        parent.external_id, child.external_id = "critical-thinking", "inference"
        parent.save()
        child.save()
        make_leaf_criterion(parent, course_run, default_rule_profile, "p1")
        _tag_blocks(child, course_run, "s1")
        skipped, entries, relative = child, [_competency(child, _group(_criterion("s1")))], parent
    elif case == "listed_twice":
        _tag_blocks(tag, course_run, "s1")
        entry = _competency(tag, _group(_criterion("s1")))
        skipped, entries = tag, [entry, entry]
    else:
        entry, skipped = _skipped_case(case, tag, course_run, competency_taxonomy)
        entries = [entry]
    counts = (Taxonomy.objects.count(), Tag.objects.count(), ObjectTag.objects.count())
    relative_before = _snapshot(relative, course_run) if relative is not None else None
    _import(course_run, *entries, _competency(other_tag, _group(_criterion("o1"))))
    assert (Taxonomy.objects.count(), Tag.objects.count(), ObjectTag.objects.count()) == counts
    if skipped is not None:
        assert not CompetencyCriteriaGroup.objects.filter(tag=skipped).exists()
    if relative is not None:
        assert relative_before is not None
        assert _snapshot(relative, course_run) == relative_before
    assert _snapshot(other_tag, course_run)["groups"][0]["criteria"] == ["o1"]
    no_live_taxonomy = "Skipping competency {!r}: no live competency taxonomy {!r}."
    skip_lines = {
        "no_taxonomy": [no_live_taxonomy.format(tag.external_id, "nope")],
        "plain_taxonomy": [no_live_taxonomy.format("plain", "plain-v1")],
        "no_tag": [(
            f"Skipping competency 'missing': taxonomy {tag.taxonomy.export_id!r} has no such tag: "
            "Tag matching query does not exist."
        )],
        "archived_tag": [f"Skipping competency {tag.external_id!r}: its tag is archived."],
        "archived_taxonomy": [no_live_taxonomy.format(tag.external_id, tag.taxonomy.export_id)],
        "free_text": [(
            "Skipping competency 'free': taxonomy 'free-v1' has no such tag: "
            "tag_for_external_id() doesn't work for free text taxonomies."
        )],
        "relative_has_live_rule": [(
            f"Skipping competency {entries[0]['tag_external_id']!r}: a taxonomy relative already has a live rule in "
            f"{course_run.course_key}."
        )],
        "listed_twice": [f"Skipping competency {tag.external_id!r}: the file lists tag {tag.id} more than once."] * 2,
    }[case]
    assert _api_log(caplog) == [
        *[(logging.INFO, line) for line in skip_lines],
        _summary(course_run, 1, 1, skipped=len(skip_lines)),
    ]


def test_tag_with_two_case_variants_is_skipped(monkeypatch, tag, course_run, caplog):
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s1")

    def _ambiguous(_taxonomy, _external_id):
        raise Tag.MultipleObjectsReturned

    monkeypatch.setattr(Taxonomy, "tag_for_external_id", _ambiguous)
    _import(course_run, _competency(tag, _group(_criterion("s1"))))
    assert not CompetencyCriteriaGroup.objects.filter(tag=tag).exists()
    assert _api_log(caplog) == [
        (logging.INFO, (
            f"Skipping competency {tag.external_id!r}: taxonomy {tag.taxonomy.export_id!r} has more than one tag "
            "with that external_id, ignoring case."
        )),
        _summary(course_run, 0, 0, skipped=1),
    ]


def test_untagged_block_skips_only_its_rule(tag, other_tag, course_run):
    _tag_blocks(tag, course_run, "s1")
    _tag_blocks(other_tag, course_run, "s2")
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2"), _criterion("s3"))))
    assert _snapshot(tag, course_run)["groups"][0]["criteria"] == ["s1"]


def test_archived_object_tag_skips_its_rule(tag, course_run):
    _tag_blocks(tag, course_run, "s1", "s2")
    ObjectTag.objects.filter(object_id=usage_key(course_run, "s2")).update(archived=True)
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2"))))
    assert _snapshot(tag, course_run)["groups"][0]["criteria"] == ["s1"]
    assert not CompetencyCriteriaGroup.objects.filter(
        criteria__object_tag__object_id=usage_key(course_run, "s2"),
    ).exists()


def test_group_with_no_importable_rules_is_left_out(tag, course_run):
    _tag_blocks(tag, course_run, "s1")
    _import(course_run, _competency(
        tag, _group(_criterion("s1"), name="Kept", ordering=0), _group(_criterion("zz"), name="Empty", ordering=1),
        _group(name="Bare", ordering=2),
    ))
    assert [g["name"] for g in _snapshot(tag, course_run)["groups"]] == ["Kept"]
    assert not CompetencyCriteriaGroup.objects.filter(name__in=["Empty", "Bare"]).exists()


def test_competency_with_no_importable_rules_creates_nothing(tag, course_run):
    _import(course_run, _competency(tag, _group(_criterion("s1"))))
    assert not CompetencyCriteriaGroup.objects.filter(tag=tag).exists()


def test_existing_live_root_gains_one_more_course(tag, course_run, organization, default_rule_profile):
    other = make_course_run(organization, "Other100", "Spring2026")
    make_leaf_criterion(tag, other, default_rule_profile, "x1")
    before = _snapshot(tag, other)
    _tag_blocks(tag, course_run, "s1")
    _import(course_run, _competency(tag, _group(_criterion("s1"))))
    assert _snapshot(tag, other) == before
    assert _snapshot(tag, course_run)["groups"][0]["criteria"] == ["s1"]
    assert CompetencyCriteriaGroup.objects.filter(tag=tag, parent=None).count() == 1


def test_archived_root_is_revived_not_duplicated(tag, course_run, organization, default_rule_profile):
    other = make_course_run(organization, "Other100", "Spring2026")
    make_leaf_criterion(tag, other, default_rule_profile, "x1")
    CompetencyCriteriaGroup.objects.filter(tag=tag).update(archived=True)
    _tag_blocks(tag, course_run, "s1")
    _import(course_run, _competency(tag, _group(_criterion("s1"))))
    root = CompetencyCriteriaGroup.objects.get(tag=tag, parent=None)
    assert not root.archived
    assert CompetencyCriteriaGroup.objects.get(tag=tag, course=other).archived
    assert _snapshot(tag, course_run)["groups"][0]["criteria"] == ["s1"]


def test_subsection_in_two_file_groups_is_created_in_both(tag, course_run):
    _tag_blocks(tag, course_run, "s1")
    _import(course_run, _competency(
        tag, _group(_criterion("s1"), name="A"), _group(_criterion("s1"), name="B", ordering=1),
    ))
    assert [g["criteria"] for g in _snapshot(tag, course_run)["groups"]] == [["s1"], ["s1"]]


def test_relative_imported_earlier_from_the_same_file_skips_the_later_one(
    course_run, competency_taxonomy, caplog,
):
    caplog.set_level(logging.INFO)
    _, parent, child, _ = make_skill_family(competency_taxonomy)
    parent.external_id, child.external_id = "critical-thinking", "inference"
    parent.save()
    child.save()
    _tag_blocks(parent, course_run, "s1")
    _tag_blocks(child, course_run, "s2")
    _import(course_run, _competency(parent, _group(_criterion("s1"))), _competency(child, _group(_criterion("s2"))))
    assert _snapshot(parent, course_run)["groups"][0]["criteria"] == ["s1"]
    assert not CompetencyCriteriaGroup.objects.filter(tag=child).exists()
    competency_skips = [
        r.getMessage() for r in caplog.records
        if r.name == "openedx_learning.applets.cbe.api" and r.levelno == logging.INFO
        and r.getMessage().startswith("Skipping competency")
    ]
    assert competency_skips == [(
        f"Skipping competency {child.external_id!r}: a taxonomy relative already has a live rule in "
        f"{course_run.course_key}."
    )]


def test_failure_rolls_back_only_that_competency(monkeypatch, tag, other_tag, course_run):
    _tag_blocks(tag, course_run, "s1")
    _tag_blocks(other_tag, course_run, "o1")
    original = cbe_api.create_competency_criterion

    def _failing(group, *args, **kwargs):
        if group.tag_id == other_tag.id:
            raise RuntimeError("boom")
        return original(group, *args, **kwargs)

    monkeypatch.setattr(cbe_api, "create_competency_criterion", _failing)
    with pytest.raises(RuntimeError):
        _import(
            course_run, _competency(tag, _group(_criterion("s1"))), _competency(other_tag, _group(_criterion("o1"))),
        )
    assert _snapshot(tag, course_run)["groups"][0]["criteria"] == ["s1"]
    assert not CompetencyCriteriaGroup.objects.filter(tag=other_tag).exists()


def _api_log(caplog) -> list[tuple[int, str]]:
    """Return (level, message) for every record the cbe api logger emitted."""
    return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "openedx_learning.applets.cbe.api"]


@pytest.mark.parametrize("contents, reason", [
    (b"\xff not json",
     "the file is not valid JSON: 'utf-8' codec can't decode byte 0xff in position 0: invalid start byte"),
    (json.dumps({"version": 2, "competencies": []}).encode(),
     "the file is version 2, but this instance reads up to version 1"),
])
def test_unreadable_file_logs_a_warning_and_imports_nothing(contents, reason, caplog, course_run):
    caplog.set_level(logging.INFO)
    import_competency_criteria_for_course(course_run.course_key, contents)
    assert _api_log(caplog) == [
        (logging.WARNING, f"Not importing competency criteria into {course_run.course_key}: {reason}"),
    ]
    assert not CompetencyCriteriaGroup.objects.exists()


def test_unknown_course_run_logs_a_warning(tag, caplog, course_run):
    caplog.set_level(logging.INFO)
    CourseRun.objects.filter(pk=course_run.pk).delete()
    import_competency_criteria_for_course(course_run.course_key, _file(_competency(tag, _group(_criterion("s1")))))
    assert _api_log(caplog) == [
        (logging.WARNING, f"Not importing competency criteria: no course run {course_run.course_key}."),
    ]
    assert not CompetencyCriteriaGroup.objects.exists()


def test_malformed_entry_skips_only_itself(tag, course_run):
    _tag_blocks(tag, course_run, "s1", "s2")
    bad = _criterion("s1")
    del bad["block_id"]
    _import(course_run, _competency(tag, _group(bad, _criterion("s2"))))
    assert _snapshot(tag, course_run)["groups"][0]["criteria"] == ["s2"]


def test_takes_no_user_and_checks_no_permission():
    assert list(inspect.signature(import_competency_criteria_for_course).parameters) == ["course_key", "contents"]


def _existing_group(
    tag, run, *block_ids, name="Essays", operator="AND", ordering=0, profile,
) -> CompetencyCriteriaGroup:
    """Create a live bottom-tier group holding one live rule per block, on the block's own ObjectTag."""
    group = _create_leaf_group(tag, run, operator)
    # The course-level group matches the file's default operator, so only a test about operators sees a difference.
    CompetencyCriteriaGroup.objects.filter(tag=tag, course=run).update(logic_operator="AND")
    group.name = name
    group.ordering = ordering
    group.save()
    for block_id in block_ids:
        object_tag, _created = ObjectTag.objects.get_or_create(
            object_id=usage_key(run, block_id), taxonomy=tag.taxonomy, tag=tag,
        )
        CompetencyCriterion.objects.create(group=group, object_tag=object_tag, rule_profile=profile)
    return group


def _status(criterion, user, now) -> StudentCompetencyCriterionStatus:
    """Record that ``user`` demonstrated ``criterion``."""
    return StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )


def _criterion_of(group, block_id) -> CompetencyCriterion:
    return group.criteria.get(object_tag__object_id__endswith=f"block@{block_id}")


def _summary(run, groups, rules, skipped=0) -> tuple[int, str]:
    return logging.INFO, (
        f"Imported competency criteria into {run.course_key}: created {groups} groups below the course level and "
        f"{rules} rules, "
        f"skipped {skipped} competencies."
    )


def _kept(group, file_name, *, file_operator="AND") -> tuple[int, str]:
    return logging.INFO, (
        f"Keeping group {group.id} as it is: it is {group.name!r} ({group.logic_operator}) and the file has "
        f"{file_name!r} ({file_operator})."
    )


def _no_rule(tag, run) -> tuple[int, str]:
    return logging.INFO, f"Competency {tag.external_id!r} has no rule to import into {run.course_key}."


def _history_per_row() -> tuple[Counter, Counter]:
    """Return how many history rows each existing criterion and group has, by id."""
    criterion_history = apps.get_model("openedx_learning", "HistoricalCompetencyCriterion")
    group_history = apps.get_model("openedx_learning", "HistoricalCompetencyCriteriaGroup")
    return (
        Counter(criterion_history.objects.values_list("id", flat=True)),
        Counter(group_history.objects.values_list("id", flat=True)),
    )


def _assert_history_kept(before: tuple[Counter, Counter]) -> None:
    """Assert that no row that existed in ``before`` was saved again."""
    after = _history_per_row()
    for kept, now_counts in zip(before, after):
        assert {row_id: now_counts[row_id] for row_id in kept} == dict(kept)


def _history_counts() -> tuple[int, int]:
    return (
        apps.get_model("openedx_learning", "HistoricalCompetencyCriterion").objects.count(),
        apps.get_model("openedx_learning", "HistoricalCompetencyCriteriaGroup").objects.count(),
    )


def _essays(criteria, *, name="Essays", operator="AND", ordering=0, groups=()):
    """The snapshot of a live group with no children unless ``groups`` is given."""
    return {
        "name": name, "ordering": ordering, "logic_operator": operator, "criteria": criteria, "groups": list(groups),
    }


def test_same_file_twice_changes_nothing(tag, course_run):
    _tag_blocks(tag, course_run, "s1", "s2", "s3")
    contents = _competency(
        tag, _group(_criterion("s1"), _criterion("s2"), name="Essays"),
        _group(_criterion("s3"), name="Quizzes", ordering=1), root_operator="OR",
    )
    _import(course_run, contents)
    after_first = (
        _snapshot(tag, course_run), CompetencyCriteriaGroup.objects.count(), CompetencyCriterion.objects.count(),
        _history_counts(),
    )
    _import(course_run, contents)
    assert (
        _snapshot(tag, course_run), CompetencyCriteriaGroup.objects.count(), CompetencyCriterion.objects.count(),
        _history_counts(),
    ) == after_first


def test_missing_rule_joins_its_siblings_group(caplog, *, tag, course_run, default_rule_profile, user, now):
    caplog.set_level(logging.INFO)
    group = _existing_group(tag, course_run, "s1", "s2", "s3", profile=default_rule_profile)
    status = _status(_criterion_of(group, "s1"), user, now)
    status_before = list(StudentCompetencyCriterionStatus.objects.filter(pk=status.pk).order_by("pk").values())
    _tag_blocks(tag, course_run, "s4")
    history_before = _history_per_row()
    _import(course_run, _competency(tag, _group(*(_criterion(f"s{i}") for i in range(1, 5)))))
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1", "s2", "s3", "s4"])]
    assert CompetencyCriteriaGroup.objects.filter(tag=tag, name="Essays").get().id == group.id
    assert list(StudentCompetencyCriterionStatus.objects.filter(pk=status.pk).order_by("pk").values()) == status_before
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_summary(course_run, 0, 1)]


@pytest.mark.parametrize("removal", ["deleted", "archived"])
def test_removed_file_group_is_recreated(caplog, removal, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    first = _existing_group(tag, course_run, "s1", name="G1", ordering=0, profile=default_rule_profile)
    second = _existing_group(tag, course_run, "s2", name="G2", ordering=1, profile=default_rule_profile)
    old = _existing_group(tag, course_run, "s3", name="G3", ordering=2, profile=default_rule_profile)
    if removal == "archived":
        CompetencyCriteriaGroup.objects.filter(pk=old.pk).update(archived=True)
        CompetencyCriterion.objects.filter(group=old).update(archived=True)
    else:
        CompetencyCriterion.objects.filter(group=old).delete()
        old.delete()
        ObjectTag.objects.get_or_create(object_id=usage_key(course_run, "s3"), taxonomy=tag.taxonomy, tag=tag)
    first_before, second_before = (_snapshot_group(g, with_ordering=True) for g in (first, second))
    history_before = _history_per_row()
    _import(course_run, _competency(
        tag, _group(_criterion("s1"), name="G1", ordering=0), _group(_criterion("s2"), name="G2", ordering=1),
        _group(_criterion("s3"), name="G3", operator="OR", ordering=2),
    ))
    assert _snapshot(tag, course_run)["groups"] == [
        first_before, second_before, _essays(["s3"], name="G3", operator="OR", ordering=2),
    ]
    if removal == "archived":
        old.refresh_from_db()
        assert old.archived
        assert list(CompetencyCriterion.objects.filter(group=old).values_list("archived", flat=True)) == [True]
        assert CompetencyCriteriaGroup.objects.filter(name="G3").count() == 2
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_summary(course_run, 1, 1)]


def test_moved_rule_stays_where_it_is(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    first = _existing_group(tag, course_run, "s2", "s3", name="G1", profile=default_rule_profile)
    second = _existing_group(tag, course_run, "s1", "s4", name="G2", ordering=1, profile=default_rule_profile)
    before = (
        _snapshot(tag, course_run), list(CompetencyCriteriaGroup.objects.order_by("pk").values()),
        list(CompetencyCriterion.objects.order_by("pk").values()), _history_counts(),
    )
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2"), _criterion("s3"), name="G1")))
    assert (
        _snapshot(tag, course_run), list(CompetencyCriteriaGroup.objects.order_by("pk").values()),
        list(CompetencyCriterion.objects.order_by("pk").values()), _history_counts(),
    ) == before
    assert _api_log(caplog) == [
        (logging.INFO,
         f"Skipping the file group 'G1': its blocks have rules in 2 groups of the run ({first.id}, {second.id})."),
        _no_rule(tag, course_run),
        _summary(course_run, 0, 0),
    ]


def test_merged_groups_both_add_to_one_group(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    merged = _existing_group(tag, course_run, "sA", "sC", name="M", profile=default_rule_profile)
    _tag_blocks(tag, course_run, "sB", "sD")
    groups_before = CompetencyCriteriaGroup.objects.count()
    history_before = _history_per_row()
    _import(course_run, _competency(
        tag, _group(_criterion("sA"), _criterion("sB"), name="G1"),
        _group(_criterion("sC"), _criterion("sD"), name="G2", ordering=1),
    ))
    assert _snapshot(tag, course_run)["groups"] == [_essays(["sA", "sB", "sC", "sD"], name="M")]
    assert CompetencyCriteriaGroup.objects.count() == groups_before
    assert CompetencyCriteriaGroup.objects.get(tag=tag, name="M").id == merged.id
    assert _api_log(caplog) == [_kept(merged, "G1"), _kept(merged, "G2"), _summary(course_run, 0, 2)]
    _assert_history_kept(history_before)


def test_present_rule_keeps_its_threshold(caplog, *, tag, course_run, default_rule_profile, user, now):
    caplog.set_level(logging.INFO)
    group = _existing_group(tag, course_run, "s1", profile=default_rule_profile)
    CompetencyCriterion.objects.filter(group=group).update(
        rule_profile=None, rule_type_override="Grade", rule_payload_override={**PROFILE_80, "value": 0.8},
    )
    _status(_criterion_of(group, "s1"), user, now)
    before = (
        list(CompetencyCriterion.objects.order_by("pk").values()),
        list(StudentCompetencyCriterionStatus.objects.order_by("pk").values()),
        _history_counts(),
    )
    file_payload = {**PROFILE_80, "value": 0.75}
    _import(course_run, _competency(tag, _group(_criterion("s1", payload=file_payload, source="override"))))
    after = (
        list(CompetencyCriterion.objects.order_by("pk").values()),
        list(StudentCompetencyCriterionStatus.objects.order_by("pk").values()),
        _history_counts(),
    )
    assert after == before
    assert _api_log(caplog) == [
        (logging.INFO, (
            f"Keeping the existing rule on {usage_key(course_run, 's1')} instead of adding the file's for group "
            f"{group.id}: the file has 'Grade' {file_payload}, the run has Grade {{'op': 'gte', 'scale': 'percent', "
            "'value': 0.8}."
        )),
        _no_rule(tag, course_run),
        _summary(course_run, 0, 0),
    ]


def test_matched_groups_keep_their_names_and_operators(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    old = _existing_group(tag, course_run, "s1", name="Old name", operator="OR", profile=default_rule_profile)
    CompetencyCriteriaGroup.objects.filter(tag=tag, course=course_run).update(logic_operator="OR")
    _tag_blocks(tag, course_run, "s2")
    group_history_before = _history_counts()[1]
    _import(course_run, _competency(
        tag, _group(_criterion("s1"), _criterion("s2"), name="Essays", operator="AND"), course_operator="AND",
    ))
    assert _snapshot(tag, course_run) == {
        "name": f"{tag.value} — {course_run.title}", "logic_operator": "OR", "criteria": [],
        "groups": [_essays(["s1", "s2"], name="Old name", operator="OR")],
    }
    assert _history_counts()[1] == group_history_before
    course_level = CompetencyCriteriaGroup.objects.get(tag=tag, course=course_run)
    assert _api_log(caplog) == [
        (logging.INFO,
         f"Keeping the course-level group {course_level.id} as it is: its operator is OR and the file has AND."),
        _kept(old, "Essays"),
        _summary(course_run, 0, 1),
    ]


def test_split_file_group_adds_nothing(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    first = _existing_group(tag, course_run, "s1", name="G1", profile=default_rule_profile)
    second = _existing_group(tag, course_run, "s2", name="G2", ordering=1, profile=default_rule_profile)
    _tag_blocks(tag, course_run, "s3")
    before = _snapshot(tag, course_run), list(CompetencyCriterion.objects.order_by("pk").values()), _history_counts()
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2"), _criterion("s3"))))
    assert (
        _snapshot(tag, course_run), list(CompetencyCriterion.objects.order_by("pk").values()), _history_counts(),
    ) == before
    assert not CompetencyCriterion.objects.filter(object_tag__object_id=usage_key(course_run, "s3")).exists()
    assert _api_log(caplog) == [
        (logging.INFO,
         f"Skipping the file group 'Essays': its blocks have rules in 2 groups of the run ({first.id}, {second.id})."),
        _no_rule(tag, course_run),
        _summary(course_run, 0, 0),
    ]


def test_rules_the_file_does_not_describe_are_left_alone(caplog, *, tag, course_run, default_rule_profile, user, now):
    caplog.set_level(logging.INFO)
    unrelated = _existing_group(tag, course_run, "s9", name="G9", ordering=5, profile=default_rule_profile)
    _status(_criterion_of(unrelated, "s9"), user, now)
    before = _snapshot_group(unrelated, with_ordering=True)
    status_before = list(StudentCompetencyCriterionStatus.objects.order_by("pk").values())
    rows_before = list(CompetencyCriterion.objects.order_by("pk").values()), _history_counts()
    _tag_blocks(tag, course_run, "s1")
    history_before = _history_per_row()
    _import(course_run, _competency(tag, _group(_criterion("s1"))))
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1"]), before]
    assert list(CompetencyCriterion.objects.filter(group=unrelated).order_by("pk").values()) == [
        row for row in rows_before[0] if row["group_id"] == unrelated.id
    ]
    assert list(StudentCompetencyCriterionStatus.objects.order_by("pk").values()) == status_before
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_summary(course_run, 1, 1)]


def test_archived_course_level_group_skips_the_competency(
    caplog, tag, other_tag, course_run, default_rule_profile,
):
    caplog.set_level(logging.INFO)
    make_leaf_criterion(tag, course_run, default_rule_profile, "x1")
    CompetencyCriteriaGroup.objects.filter(tag=tag).update(archived=True)
    CompetencyCriterion.objects.filter(group__tag=tag).update(archived=True)
    _tag_blocks(other_tag, course_run, "o1")
    before = list(CompetencyCriteriaGroup.objects.filter(tag=tag).order_by("pk").values()), list(
        CompetencyCriterion.objects.filter(group__tag=tag).order_by("pk").values(),
    )
    history_model = apps.get_model("openedx_learning", "HistoricalCompetencyCriteriaGroup")
    group_history = history_model.objects.filter(tag_id=tag.id)
    history_before = group_history.count()
    _import(course_run, _competency(tag, _group(_criterion("x1"))), _competency(other_tag, _group(_criterion("o1"))))
    assert (
        list(CompetencyCriteriaGroup.objects.filter(tag=tag).order_by("pk").values()),
        list(CompetencyCriterion.objects.filter(group__tag=tag).order_by("pk").values()),
    ) == before
    assert not CompetencyCriteriaGroup.objects.filter(tag=tag, archived=False).exists()
    assert group_history.count() == history_before
    assert _snapshot(other_tag, course_run)["groups"] == [_essays(["o1"])]
    assert _api_log(caplog) == [
        (logging.INFO, (
            f"Skipping competency {tag.external_id!r}: its course-level group in {course_run.course_key} is archived."
        )),
        _summary(course_run, 1, 1, skipped=1),
    ]


def test_archived_counterpart_in_the_matching_group_is_skipped(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    group = _existing_group(tag, course_run, "s1", "s2", profile=default_rule_profile)
    CompetencyCriterion.objects.filter(pk=_criterion_of(group, "s2").pk).update(archived=True)
    rows_before = list(CompetencyCriterion.objects.order_by("pk").values()), _history_counts()
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2"))))
    assert (list(CompetencyCriterion.objects.order_by("pk").values()), _history_counts()) == rows_before
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1"])]
    assert list(
        CompetencyCriterion.objects.filter(object_tag__object_id=usage_key(course_run, "s2")).values_list(
            "group_id", "archived",
        )
    ) == [(group.id, True)]
    assert _api_log(caplog) == [
        (logging.INFO, (
            f"Skipping the rule on {usage_key(course_run, 's2')} in group {group.id}: the group has an archived rule "
            "for it."
        )),
        _no_rule(tag, course_run),
        _summary(course_run, 0, 0),
    ]


def test_archived_counterpart_without_live_siblings_is_created_in_a_new_group(
    caplog, tag, course_run, default_rule_profile,
):
    caplog.set_level(logging.INFO)
    group = _existing_group(tag, course_run, "s2", "s9", name="Other", ordering=5, profile=default_rule_profile)
    archived = _criterion_of(group, "s2")
    CompetencyCriterion.objects.filter(pk=archived.pk).update(archived=True)
    history_before = _history_per_row()
    _import(course_run, _competency(tag, _group(_criterion("s2"))))
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s2"]), _essays(["s9"], name="Other", ordering=5)]
    archived.refresh_from_db()
    assert (archived.group_id, archived.archived) == (group.id, True)
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_summary(course_run, 1, 1)]


def test_archived_counterpart_in_another_group_does_not_block(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    first = _existing_group(tag, course_run, "s1", name="G1", profile=default_rule_profile)
    other = _existing_group(tag, course_run, "s2", "s9", name="G2", ordering=1, profile=default_rule_profile)
    archived_pk = _criterion_of(other, "s2").pk
    CompetencyCriterion.objects.filter(pk=archived_pk).update(archived=True)
    archived_before = list(CompetencyCriterion.objects.filter(pk=archived_pk).values())
    history_before = _history_per_row()
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2"))))
    assert _snapshot(tag, course_run)["groups"] == [
        _essays(["s1", "s2"], name="G1"), _essays(["s9"], name="G2", ordering=1),
    ]
    archived_after = list(CompetencyCriterion.objects.filter(pk=archived_pk).values())
    assert archived_after == archived_before
    assert (archived_after[0]["archived"], archived_after[0]["group_id"]) == (True, other.id)
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_kept(first, 'Essays'), _summary(course_run, 0, 1)]


def test_live_empty_group_is_neither_matched_nor_removed(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    empty = _existing_group(tag, course_run, name="Empty", ordering=5, profile=default_rule_profile)
    _tag_blocks(tag, course_run, "s1")
    history_before = _history_per_row()
    _import(course_run, _competency(tag, _group(_criterion("s1"))))
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1"]), _essays([], name="Empty", ordering=5)]
    assert not CompetencyCriteriaGroup.objects.get(pk=empty.pk).archived
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_summary(course_run, 1, 1)]


def test_rule_on_an_archived_association_counts_as_present(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    _existing_group(tag, course_run, "s1", "s2", profile=default_rule_profile)
    ObjectTag.objects.filter(object_id=usage_key(course_run, "s1")).update(archived=True)
    _tag_blocks(tag, course_run, "s3")
    history_before = _history_per_row()
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2"), _criterion("s3"))))
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1", "s2", "s3"])]
    assert CompetencyCriterion.objects.filter(object_tag__object_id=usage_key(course_run, "s1")).count() == 1
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_summary(course_run, 0, 1)]


PARSER_LOG = "openedx_learning.applets.cbe.criteria_file"


def _family(competency_taxonomy):
    """Return a taxonomy parent and its child tag, with the external ids the file names them by."""
    _, parent, child, _ = make_skill_family(competency_taxonomy)
    parent.external_id, child.external_id = "critical-thinking", "inference"
    parent.save()
    child.save()
    return parent, child


def test_course_level_rule_gets_a_group_of_its_own(caplog, tag, course_run):
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s0", "s1")
    _import(course_run, _competency(tag, _group(_criterion("s1"), name="Essays"), criteria=[_criterion("s0")]))
    assert _snapshot(tag, course_run) == {
        "name": f"{tag.value} — {course_run.title}", "logic_operator": "AND", "criteria": [], "groups": [
            _essays(["s0"], name="", operator="OR"), _essays(["s1"]),
        ],
    }
    assert _api_log(caplog) == [_summary(course_run, 2, 2)]


def test_course_level_rules_each_get_a_group_of_their_own(caplog, tag, course_run):
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s0", "s1")
    contents = _competency(tag, criteria=[_criterion("s0"), _criterion("s1")], course_operator="AND")
    _import(course_run, contents)
    assert _snapshot(tag, course_run) == {
        "name": f"{tag.value} — {course_run.title}", "logic_operator": "AND", "criteria": [], "groups": [
            _essays(["s0"], name="", operator="OR"), _essays(["s1"], name="", operator="OR"),
        ],
    }
    assert _api_log(caplog) == [_summary(course_run, 2, 2)]
    rows_before = (
        list(CompetencyCriteriaGroup.objects.order_by("pk").values()),
        list(CompetencyCriterion.objects.order_by("pk").values()),
    )
    snapshot_before = _snapshot(tag, course_run)
    history_before = _history_per_row()
    caplog.clear()
    _import(course_run, contents)
    assert (
        list(CompetencyCriteriaGroup.objects.order_by("pk").values()),
        list(CompetencyCriterion.objects.order_by("pk").values()),
    ) == rows_before
    assert _snapshot(tag, course_run) == snapshot_before
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_no_rule(tag, course_run), _summary(course_run, 0, 0)]


@pytest.mark.usefixtures("allow_object_level_tagging")
def test_block_in_two_file_groups_blocks_both_on_reimport(caplog, tag, course_run, user):
    _tag_blocks(tag, course_run, "s1", "s2", "s3")
    contents = _competency(tag, _group(_criterion("s1"), _criterion("s2")), _group(
        _criterion("s1"), _criterion("s3"), name="B", ordering=1,
    ))
    _import(course_run, contents)
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1", "s2"], name="Essays"), _essays(
        ["s1", "s3"], name="B", ordering=1,
    )]
    group_ids = sorted(CompetencyCriteriaGroup.objects.filter(tag=tag, parent__course=course_run).values_list(
        "id", flat=True,
    ))
    s2_rule = CompetencyCriterion.objects.get(object_tag__object_id=usage_key(course_run, "s2"))
    assert not delete_or_archive_competency_criterion(s2_rule.id, user).archived
    rows_before = (
        list(CompetencyCriteriaGroup.objects.order_by("pk").values()),
        list(CompetencyCriterion.objects.order_by("pk").values()),
    )
    history_before = _history_per_row()
    caplog.clear()
    caplog.set_level(logging.INFO)
    _import(course_run, contents)
    assert (
        list(CompetencyCriteriaGroup.objects.order_by("pk").values()),
        list(CompetencyCriterion.objects.order_by("pk").values()),
    ) == rows_before
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1"], name="Essays"), _essays(
        ["s1", "s3"], name="B", ordering=1,
    )]
    assert not CompetencyCriterion.objects.filter(object_tag__object_id=usage_key(course_run, "s2")).exists()
    _assert_history_kept(history_before)
    ids = ", ".join(str(group_id) for group_id in group_ids)
    assert _api_log(caplog) == [
        (logging.INFO, f"Skipping the file group 'Essays': its blocks have rules in 2 groups of the run ({ids})."),
        (logging.INFO, f"Skipping the file group 'B': its blocks have rules in 2 groups of the run ({ids})."),
        _no_rule(tag, course_run),
        _summary(course_run, 0, 0),
    ]


def test_course_level_rule_is_not_duplicated_on_reimport(caplog, tag, course_run):
    _tag_blocks(tag, course_run, "s0")
    contents = _competency(tag, criteria=[_criterion("s0")])
    _import(course_run, contents)
    rows_before = (
        list(CompetencyCriteriaGroup.objects.order_by("pk").values()),
        list(CompetencyCriterion.objects.order_by("pk").values()),
    )
    history_before = _history_per_row()
    caplog.clear()
    caplog.set_level(logging.INFO)
    _import(course_run, contents)
    assert (
        list(CompetencyCriteriaGroup.objects.order_by("pk").values()),
        list(CompetencyCriterion.objects.order_by("pk").values()),
    ) == rows_before
    assert CompetencyCriterion.objects.filter(object_tag__object_id=usage_key(course_run, "s0")).count() == 1
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_no_rule(tag, course_run), _summary(course_run, 0, 0)]


def test_nested_file_group_skips_its_competency(caplog, tag, other_tag, course_run):
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s1", "s2")
    _tag_blocks(other_tag, course_run, "o1")
    nested = _competency(tag, _group(_criterion("s1"), name="Essays", groups=[_group(_criterion("s2"), name="Inner")]))
    _import(course_run, nested, _competency(other_tag, _group(_criterion("o1"))))
    assert not CompetencyCriteriaGroup.objects.filter(tag=tag).exists()
    assert not CompetencyCriterion.objects.filter(group__tag=tag).exists()
    assert _snapshot(other_tag, course_run)["groups"] == [_essays(["o1"])]
    assert [(r.levelno, r.getMessage()) for r in caplog.records if r.name == PARSER_LOG] == [(
        logging.INFO, (
            "Skipping a competency in the competency criteria file due to a failed parse: "
            "group 'Essays' has child groups, which authoring can't create (competency 'writing-poetry')"
        ),
    )]
    assert _api_log(caplog) == [_summary(course_run, 1, 1, skipped=1)]


def test_rule_in_an_admin_nested_group_counts_as_present(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    outer = _existing_group(tag, course_run, "s1", name="G1", profile=default_rule_profile)
    inner = CompetencyCriteriaGroup.objects.create(
        tag=tag, course=None, parent=outer, name="Inner", logic_operator="OR",
    )
    object_tag = ObjectTag.objects.create(object_id=usage_key(course_run, "s2"), taxonomy=tag.taxonomy, tag=tag)
    CompetencyCriterion.objects.create(group=inner, object_tag=object_tag, rule_profile=default_rule_profile)
    _tag_blocks(tag, course_run, "s3")
    history_before = _history_per_row()
    groups_before = list(CompetencyCriteriaGroup.objects.order_by("pk").values())
    rules_before = list(CompetencyCriterion.objects.order_by("pk").values())
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2"), _criterion("s3"), name="G1")))
    assert _snapshot(tag, course_run)["groups"] == [
        _essays(["s1", "s3"], name="G1", groups=[_essays(["s2"], name="Inner", operator="OR")]),
    ]
    assert CompetencyCriterion.objects.filter(object_tag__object_id=usage_key(course_run, "s2")).count() == 1
    assert list(CompetencyCriteriaGroup.objects.order_by("pk").values()) == groups_before
    assert [row for row in CompetencyCriterion.objects.order_by("pk").values() if row in rules_before] == rules_before
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_summary(course_run, 0, 1)]


def test_file_group_matches_a_group_on_its_own_rules_only(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    outer = _existing_group(tag, course_run, "s1", name="G1", profile=default_rule_profile)
    inner = CompetencyCriteriaGroup.objects.create(
        tag=tag, course=None, parent=outer, name="Inner", logic_operator="OR",
    )
    object_tag = ObjectTag.objects.create(object_id=usage_key(course_run, "s2"), taxonomy=tag.taxonomy, tag=tag)
    CompetencyCriterion.objects.create(group=inner, object_tag=object_tag, rule_profile=default_rule_profile)
    _tag_blocks(tag, course_run, "s3")
    history_before = _history_per_row()
    groups_before = list(CompetencyCriteriaGroup.objects.order_by("pk").values())
    rules_before = list(CompetencyCriterion.objects.order_by("pk").values())
    _import(course_run, _competency(tag, _group(_criterion("s2"), _criterion("s3"), name="X", ordering=1)))
    assert _snapshot(tag, course_run)["groups"] == [
        _essays(["s1"], name="G1", groups=[_essays(["s2"], name="Inner", operator="OR")]),
        _essays(["s3"], name="X", ordering=1),
    ]
    assert CompetencyCriterion.objects.filter(object_tag__object_id=usage_key(course_run, "s2")).count() == 1
    assert [
        row for row in CompetencyCriteriaGroup.objects.order_by("pk").values() if row in groups_before
    ] == groups_before
    assert [row for row in CompetencyCriterion.objects.order_by("pk").values() if row in rules_before] == rules_before
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_summary(course_run, 1, 1)]


def test_block_in_the_course_level_criteria_and_in_a_file_group_gets_two_rules(caplog, tag, course_run):
    _tag_blocks(tag, course_run, "s0")
    contents = _competency(tag, _group(_criterion("s0"), name="Essays"), criteria=[_criterion("s0")])
    caplog.set_level(logging.INFO)
    _import(course_run, contents)
    assert _snapshot(tag, course_run) == {
        "name": f"{tag.value} — {course_run.title}", "logic_operator": "AND", "criteria": [], "groups": [
            _essays(["s0"], name="", operator="OR"), _essays(["s0"]),
        ],
    }
    assert CompetencyCriterion.objects.filter(object_tag__object_id=usage_key(course_run, "s0")).count() == 2
    assert _api_log(caplog) == [_summary(course_run, 2, 2)]
    rows_before = (
        list(CompetencyCriteriaGroup.objects.order_by("pk").values()),
        list(CompetencyCriterion.objects.order_by("pk").values()),
    )
    group_ids = sorted(
        CompetencyCriteriaGroup.objects.filter(tag=tag, parent__parent__isnull=False).values_list("id", flat=True),
    )
    caplog.clear()
    _import(course_run, contents)
    assert (
        list(CompetencyCriteriaGroup.objects.order_by("pk").values()),
        list(CompetencyCriterion.objects.order_by("pk").values()),
    ) == rows_before
    assert _api_log(caplog) == [
        (logging.INFO, (
            f"Skipping the file group 'Essays': its blocks have rules in 2 groups of the run "
            f"({group_ids[0]}, {group_ids[1]})."
        )),
        _no_rule(tag, course_run),
        _summary(course_run, 0, 0),
    ]


def test_relative_with_only_a_course_level_rule_in_the_file_blocks_a_later_one(
    caplog, course_run, competency_taxonomy,
):
    caplog.set_level(logging.INFO)
    parent, child = _family(competency_taxonomy)
    _tag_blocks(parent, course_run, "s0")
    _tag_blocks(child, course_run, "s2")
    _import(course_run, _competency(parent, criteria=[_criterion("s0")]), _competency(child, _group(_criterion("s2"))))
    assert _snapshot(parent, course_run) == {
        "name": f"{parent.value} — {course_run.title}", "logic_operator": "AND", "criteria": [],
        "groups": [_essays(["s0"], name="", operator="OR")],
    }
    assert not CompetencyCriteriaGroup.objects.filter(tag=child).exists()
    assert _api_log(caplog) == [
        (logging.INFO, (
            f"Skipping competency {child.external_id!r}: a taxonomy relative already has a live rule in "
            f"{course_run.course_key}."
        )),
        _summary(course_run, 1, 1, skipped=1),
    ]


def test_relative_added_by_authoring_after_an_import_is_rejected(course_run, competency_taxonomy):
    parent, child = _family(competency_taxonomy)
    _tag_blocks(parent, course_run, "s0")
    _tag_blocks(child, course_run, "s2")
    _import(course_run, _competency(parent, criteria=[_criterion("s0")]))
    with pytest.raises(ValidationError) as excinfo:
        associate_competency_criterion(child.id, usage_key(course_run, "s2"))
    assert list(excinfo.value.message_dict) == ["tag_id"]
    assert not CompetencyCriteriaGroup.objects.filter(tag=child).exists()


def test_block_listed_twice_in_a_group_gets_one_rule_with_the_first_threshold(
    caplog, tag, course_run, default_rule_profile,
):
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s1", "s2")
    lower = {**PROFILE_80, "value": 0.5}
    _import(course_run, _competency(tag, _group(
        _criterion("s1"), _criterion("s2"), _criterion("s1", payload=lower, source="override"),
    )))
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1", "s2"])]
    rules = CompetencyCriterion.objects.filter(object_tag__object_id=usage_key(course_run, "s1"))
    assert [(r.rule_profile_id, r.rule_type_override, r.rule_payload_override) for r in rules] == [
        (default_rule_profile.id, None, None),
    ]
    assert CompetencyCriterion.objects.count() == 2
    assert [(r.levelno, r.getMessage()) for r in caplog.records if r.name == PARSER_LOG] == [(
        logging.INFO, (
            "Skipping a criterion in the competency criteria file due to a duplicate: "
            f"block {usage_key(course_run, 's1')} is listed more than once in group 'Essays' of competency "
            f"{tag.external_id!r}, and only the first is kept."
        ),
    )]
    assert _api_log(caplog) == [_summary(course_run, 1, 2)]


def test_reimport_after_a_partial_failure_adds_the_rest(monkeypatch, tag, other_tag, course_run):
    _tag_blocks(tag, course_run, "s1")
    _tag_blocks(other_tag, course_run, "o1")
    original = cbe_api.create_competency_criterion

    def _failing(group, *args, **kwargs):
        if group.tag_id == other_tag.id:
            raise RuntimeError("boom")
        return original(group, *args, **kwargs)

    contents = (_competency(tag, _group(_criterion("s1"))), _competency(other_tag, _group(_criterion("o1"))))
    monkeypatch.setattr(cbe_api, "create_competency_criterion", _failing)
    with pytest.raises(RuntimeError):
        _import(course_run, *contents)
    monkeypatch.undo()
    _import(course_run, *contents)
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1"])]
    assert _snapshot(other_tag, course_run)["groups"] == [_essays(["o1"])]
    assert CompetencyCriterion.objects.count() == 2


def test_rule_two_matched_file_groups_both_add_is_added_once(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    merged = _existing_group(tag, course_run, "s1", "s2", name="M", profile=default_rule_profile)
    _tag_blocks(tag, course_run, "s5")
    _import(course_run, _competency(
        tag, _group(_criterion("s1"), _criterion("s5"), name="A"),
        _group(_criterion("s2"), _criterion("s5"), name="B", ordering=1),
    ))
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1", "s2", "s5"], name="M")]
    assert CompetencyCriterion.objects.filter(object_tag__object_id=usage_key(course_run, "s5")).count() == 1
    assert _api_log(caplog) == [
        _kept(merged, "A"), _kept(merged, "B"),
        (logging.INFO, (
            f"Skipping the rule on {usage_key(course_run, 's5')} in group {merged.id}: another file group already "
            "adds it."
        )),
        _summary(course_run, 0, 1),
    ]


def test_import_never_touches_learner_status(tag, course_run, default_rule_profile, user, now):
    group = _existing_group(tag, course_run, "s1", profile=default_rule_profile)
    _status(_criterion_of(group, "s1"), user, now)
    StudentCompetencyCriteriaGroupStatus.objects.create(
        user=user, group=group, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    _tag_blocks(tag, course_run, "s2")
    before = (
        list(StudentCompetencyCriterionStatus.objects.order_by("pk").values()),
        list(StudentCompetencyCriteriaGroupStatus.objects.order_by("pk").values()),
    )
    _import(course_run, _competency(
        tag, _group(_criterion("s1"), _criterion("s2")), _group(_criterion("s1"), name="B"),
    ))
    assert (
        list(StudentCompetencyCriterionStatus.objects.order_by("pk").values()),
        list(StudentCompetencyCriteriaGroupStatus.objects.order_by("pk").values()),
    ) == before
    new_rule = _criterion_of(group, "s2")
    assert not StudentCompetencyCriterionStatus.objects.filter(criterion=new_rule).exists()


def _export(run, *block_ids) -> str | None:
    return export_competency_criteria_for_course(run.course_key, [usage_key(run, block_id) for block_id in block_ids])


def _author(tag, run, default_rule_profile) -> None:
    """
    Build Essays (AND) [s1 on the profile, s2 at 85%] and Quizzes (OR) [s3, s4] with the authoring API.

    A queryset update sets the names and ordering, which the API can't.
    """
    _tag_blocks(tag, run, "s1", "s2", "s3", "s4")
    essays = associate_competency_criterion(
        tag.id, usage_key(run, "s1"), logic_operator="AND", rule_profile_id=default_rule_profile.id,
    ).group
    associate_competency_criterion(
        tag.id, usage_key(run, "s2"), group_id=essays.id,
        rule_type_override="Grade", rule_payload_override={**PROFILE_80, "value": 0.85},
    )
    quizzes = associate_competency_criterion(
        tag.id, usage_key(run, "s3"), logic_operator="OR", rule_profile_id=default_rule_profile.id,
    ).group
    associate_competency_criterion(
        tag.id, usage_key(run, "s4"), group_id=quizzes.id, rule_profile_id=default_rule_profile.id,
    )
    CompetencyCriteriaGroup.objects.filter(pk=essays.pk).update(name="Essays", ordering=0)
    CompetencyCriteriaGroup.objects.filter(pk=quizzes.pk).update(name="Quizzes", ordering=1)


def _without_course_group_name(text) -> dict:
    """Return the parsed file without the course-level group's label, which authoring names after the run."""
    document = json.loads(text)
    for competency in document["competencies"]:
        del competency["course_group"]["name"]
    return document


@pytest.mark.usefixtures("allow_object_level_tagging")
def test_round_trip_with_the_export(caplog, *, tag, course_run, organization, default_rule_profile, user):
    caplog.set_level(logging.INFO)
    _author(tag, course_run, default_rule_profile)
    source_text = _export(course_run, "s1", "s2", "s3", "s4")
    new_run = make_course_run(organization, "Python200", "Spring2027")
    _tag_blocks(tag, new_run, "s1", "s2", "s3", "s4")
    import_competency_criteria_for_course(new_run.course_key, source_text.encode())
    assert _api_log(caplog) == [_summary(new_run, 2, 4)]
    assert _without_course_group_name(_export(new_run, "s1", "s2", "s3", "s4")) == _without_course_group_name(
        source_text
    )
    assert _export(course_run, "s1", "s2", "s3", "s4") == source_text
    rule = CompetencyCriterion.objects.get(group__parent__course=new_run, object_tag__object_id__endswith="block@s3")
    assert not delete_or_archive_competency_criterion(rule.id, user).archived
    assert _snapshot(tag, new_run)["groups"] == [
        _essays(["s1", "s2"]), _essays(["s4"], name="Quizzes", operator="OR", ordering=1),
    ]
    assert _export(course_run, "s1", "s2", "s3", "s4") == source_text


def test_blank_external_id_resolves_where_the_taxonomy_import_wrote_the_old_id(
    tag, course_run, organization, default_rule_profile,
):
    _author(tag, course_run, default_rule_profile)
    Tag.objects.filter(pk=tag.pk).update(external_id="")
    source_text = _export(course_run, "s1", "s2", "s3", "s4")
    assert [c["tag_external_id"] for c in json.loads(source_text)["competencies"]] == [str(tag.id)]
    Tag.objects.filter(pk=tag.pk).update(external_id=str(tag.id))
    new_run = make_course_run(organization, "Python200", "Spring2027")
    _tag_blocks(tag, new_run, "s1", "s2", "s3", "s4")
    import_competency_criteria_for_course(new_run.course_key, source_text.encode())
    assert _snapshot(tag, new_run)["groups"] == [
        _essays(["s1", "s2"]), _essays(["s3", "s4"], name="Quizzes", operator="OR", ordering=1),
    ]


@pytest.mark.usefixtures("allow_object_level_tagging")
def test_imported_rules_can_be_edited_like_authored_ones(tag, course_run, user):
    _tag_blocks(tag, course_run, "s1", "s2")
    _import(course_run, _competency(tag, _group(_criterion("s1"))))
    group = CompetencyCriteriaGroup.objects.get(tag=tag, name="Essays")
    imported = group.criteria.get()
    override = {**PROFILE_80, "value": 0.6}

    added = associate_competency_criterion(tag.id, usage_key(course_run, "s2"), group_id=group.id)
    assert (added.group_id, added.object_tag.object_id) == (group.id, usage_key(course_run, "s2"))
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1", "s2"])]

    bulk_update_competency_criteria(
        [imported.id], group.id, rule_type_override="Grade", rule_payload_override=override, user=user,
    )
    imported.refresh_from_db()
    assert (imported.rule_profile_id, imported.rule_type_override, imported.rule_payload_override) == (
        None, "Grade", override,
    )

    result = delete_or_archive_competency_criterion(imported.id, user)
    assert (result.id, result.archived) == (imported.id, False)
    assert not CompetencyCriterion.objects.filter(pk=imported.id).exists()
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s2"])]


def test_import_reads_its_state_under_the_locks(
    caplog, run_when_tag_lock_is_taken, tag, course_run, default_rule_profile,
):
    """A rule created while the import waits for the Tag lock is present when the import reads."""
    caplog.set_level(logging.INFO)
    run_when_tag_lock_is_taken(lambda: make_leaf_criterion(tag, course_run, default_rule_profile, "s1"))
    _import(course_run, _competency(tag, _group(_criterion("s1"), name="Essays", operator="OR"), course_operator=None))
    assert [rule.object_tag.object_id for rule in CompetencyCriterion.objects.order_by("pk")] == [
        usage_key(course_run, "s1"),
    ]
    group = CompetencyCriteriaGroup.objects.get(tag=tag, parent__course=course_run)
    assert not CompetencyCriteriaGroup.objects.filter(tag=tag, name="Essays").exists()
    assert _api_log(caplog) == [
        _kept(group, "Essays", file_operator="OR"), _no_rule(tag, course_run), _summary(course_run, 0, 0),
    ]


def test_import_reads_the_block_tags_under_the_tag_lock(caplog, run_when_tag_lock_is_taken, tag, course_run):
    """A tag archived while the import waits for the Tag lock doesn't count as tagging the block."""
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s1")
    run_when_tag_lock_is_taken(lambda: Tag.objects.filter(pk=tag.pk).update(archived=True))
    _import(course_run, _competency(tag, _group(_criterion("s1"))))
    assert not CompetencyCriteriaGroup.objects.filter(tag=tag).exists()
    assert not CompetencyCriterion.objects.exists()
    assert _api_log(caplog) == [
        (logging.INFO, (
            f"Skipping the rule on {usage_key(course_run, 's1')} in a new group of competency "
            f"{tag.external_id!r}: the block is not tagged with the competency."
        )),
        _no_rule(tag, course_run),
        _summary(course_run, 0, 0),
    ]


def test_importing_inside_a_transaction_raises(tag, course_run):
    _tag_blocks(tag, course_run, "s1")
    with transaction.atomic(), pytest.raises(RuntimeError, match="durable atomic block"):
        _import(course_run, _competency(tag, _group(_criterion("s1"))))
    assert not CompetencyCriteriaGroup.objects.filter(tag=tag).exists()


def test_tag_lookup_ignores_ascii_case(caplog, tag, course_run):
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s1")
    _import(course_run, {**_competency(tag, _group(_criterion("s1"))), "tag_external_id": "WRITING-POETRY"})
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1"])]
    assert _api_log(caplog) == [_summary(course_run, 1, 1)]


def test_new_group_with_a_null_operator_is_created_with_or(caplog, tag, course_run):
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s1")
    _import(course_run, _competency(tag, _group(_criterion("s1"), operator=None)))
    assert list(CompetencyCriteriaGroup.objects.filter(name="Essays").values_list("logic_operator", flat=True)) == [
        "OR",
    ]
    assert _api_log(caplog) == [_summary(course_run, 1, 1)]


def test_differing_course_level_and_root_operators_are_logged_and_kept(
    caplog, tag, course_run, default_rule_profile,
):
    caplog.set_level(logging.INFO)
    _existing_group(tag, course_run, "s1", profile=default_rule_profile)
    course_level = CompetencyCriteriaGroup.objects.get(tag=tag, course=course_run)
    root = CompetencyCriteriaGroup.objects.get(tag=tag, parent=None)
    CompetencyCriteriaGroup.objects.filter(pk=course_level.pk).update(logic_operator="OR")
    CompetencyCriteriaGroup.objects.filter(pk=root.pk).update(logic_operator="AND")
    _tag_blocks(tag, course_run, "s2")
    groups_before = list(CompetencyCriteriaGroup.objects.order_by("pk").values())
    history_before = _history_per_row()
    _import(course_run, _competency(
        tag, _group(_criterion("s1"), _criterion("s2")), root_operator="OR", course_operator="AND",
    ))
    assert list(CompetencyCriteriaGroup.objects.order_by("pk").values()) == groups_before
    _assert_history_kept(history_before)
    assert _snapshot(tag, course_run)["groups"] == [_essays(["s1", "s2"])]
    assert _api_log(caplog) == [
        (logging.INFO, f"Keeping the root group {root.id} as it is: its operator is AND and the file has OR."),
        (logging.INFO,
         f"Keeping the course-level group {course_level.id} as it is: its operator is OR and the file has AND."),
        _summary(course_run, 0, 1),
    ]


def test_reimporting_a_null_group_operator_logs_no_difference(caplog, tag, course_run):
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s1")
    contents = _competency(tag, _group(_criterion("s1"), operator=None), course_operator=None)
    _import(course_run, contents)
    snapshot = _snapshot(tag, course_run)
    assert snapshot["groups"] == [_essays(["s1"], operator="OR")]
    groups_before = list(CompetencyCriteriaGroup.objects.order_by("pk").values())
    history_before = _history_per_row()
    caplog.clear()
    _import(course_run, contents)
    assert _snapshot(tag, course_run) == snapshot
    assert list(CompetencyCriteriaGroup.objects.order_by("pk").values()) == groups_before
    _assert_history_kept(history_before)
    assert _api_log(caplog) == [_no_rule(tag, course_run), _summary(course_run, 0, 0)]


def test_new_root_and_course_level_group_keep_a_null_file_operator(caplog, tag, course_run):
    caplog.set_level(logging.INFO)
    _tag_blocks(tag, course_run, "s1")
    _import(course_run, _competency(tag, _group(_criterion("s1")), root_operator=None, course_operator=None))
    root = CompetencyCriteriaGroup.objects.get(tag=tag, parent=None)
    course_level = CompetencyCriteriaGroup.objects.get(tag=tag, course=course_run)
    assert (root.logic_operator, course_level.logic_operator) == (None, None)
    assert _snapshot(tag, course_run) == {
        "name": f"{tag.value} — {course_run.title}", "logic_operator": None, "criteria": [],
        "groups": [_essays(["s1"])],
    }
    assert _api_log(caplog) == [_summary(course_run, 1, 1)]


def test_null_stored_operators_count_as_or_against_a_file_that_says_or(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    _existing_group(tag, course_run, "s1", profile=default_rule_profile)
    CompetencyCriteriaGroup.objects.filter(tag=tag, course=course_run).update(logic_operator=None)
    CompetencyCriteriaGroup.objects.filter(tag=tag, parent=None).update(logic_operator=None)
    CompetencyCriteriaGroup.objects.filter(tag=tag, name="Essays").update(logic_operator=None)
    _tag_blocks(tag, course_run, "s2")
    groups_before = list(CompetencyCriteriaGroup.objects.order_by("pk").values())
    history_before = _history_per_row()
    _import(course_run, _competency(
        tag, _group(_criterion("s1"), _criterion("s2"), operator="OR"), root_operator="OR", course_operator="OR",
    ))
    assert list(CompetencyCriteriaGroup.objects.order_by("pk").values()) == groups_before
    _assert_history_kept(history_before)
    assert _snapshot(tag, course_run) == {
        "name": f"{tag.value} — {course_run.title}", "logic_operator": None, "criteria": [],
        "groups": [_essays(["s1", "s2"], operator=None)],
    }
    assert _api_log(caplog) == [_summary(course_run, 0, 1)]


def test_stored_and_differs_from_a_null_file_course_level_operator(caplog, tag, course_run, default_rule_profile):
    caplog.set_level(logging.INFO)
    _existing_group(tag, course_run, "s1", profile=default_rule_profile)
    course_level = CompetencyCriteriaGroup.objects.get(tag=tag, course=course_run)
    _tag_blocks(tag, course_run, "s2")
    groups_before = list(CompetencyCriteriaGroup.objects.order_by("pk").values())
    history_before = _history_per_row()
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2")), course_operator=None))
    assert list(CompetencyCriteriaGroup.objects.order_by("pk").values()) == groups_before
    _assert_history_kept(history_before)
    assert _snapshot(tag, course_run) == {
        "name": f"{tag.value} — {course_run.title}", "logic_operator": "AND", "criteria": [],
        "groups": [_essays(["s1", "s2"])],
    }
    assert _api_log(caplog) == [
        (logging.INFO,
         f"Keeping the course-level group {course_level.id} as it is: its operator is AND and the file has None."),
        _summary(course_run, 0, 1),
    ]
