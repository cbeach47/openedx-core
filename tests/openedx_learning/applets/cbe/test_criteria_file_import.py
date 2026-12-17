"""Tests for import_competency_criteria_for_course into a course run that has no rules for the competency."""
import inspect
import json
import logging

import pytest

import openedx_learning.applets.cbe.api as cbe_api
from openedx_catalog.models import CourseRun
from openedx_learning.api import import_competency_criteria_for_course
from openedx_learning.models import CompetencyCriteriaGroup, CompetencyRuleProfile, CompetencyTaxonomy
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
        key=lambda s: (s["ordering"], s["name"]),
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
    before = ObjectTag.objects.count()
    _import(course_run, _competency(tag, _group(_criterion("s1"), _criterion("s2"))))
    assert ObjectTag.objects.count() == before


@pytest.mark.parametrize("source, file_value, destination_value, expect_profile", [
    ("rule_profile", 0.75, 0.75, True), ("rule_profile", 0.75, 0.8, False),
    ("override", 0.85, 0.75, False), ("override", 0.75, 0.75, True),
])
def test_threshold_follows_the_file(
    source, file_value, destination_value, expect_profile, *, tag, course_run, default_rule_profile,
):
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
    assert rule_skips == [
        f"Skipping the rule on {usage_key(course_run, 's1')} in a new group under tag {tag.id}: "
        f"its override is not accepted here: {reason}"
    ]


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
    case, *, tag, other_tag, course_run, competency_taxonomy, default_rule_profile,
):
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


def test_nested_group_and_course_level_rule_are_created_where_the_file_puts_them(
    tag, course_run,
):
    _tag_blocks(tag, course_run, "s0", "s1", "s2")
    inner = _group(_criterion("s2"), name="Inner", operator="OR", ordering=0)
    _import(course_run, _competency(
        tag, _group(_criterion("s1"), name="Essays", groups=[inner]), criteria=[_criterion("s0")],
    ))
    snapshot = _snapshot(tag, course_run)
    assert snapshot["criteria"] == ["s0"]
    assert snapshot["groups"] == [{
        "name": "Essays", "ordering": 0, "logic_operator": "AND", "criteria": ["s1"], "groups": [
            {"name": "Inner", "ordering": 0, "logic_operator": "OR", "criteria": ["s2"], "groups": []},
        ],
    }]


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
    assert competency_skips == [
        f"Skipping competency {child.id}: a taxonomy relative already has a live rule in {course_run.course_key}."
    ]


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
