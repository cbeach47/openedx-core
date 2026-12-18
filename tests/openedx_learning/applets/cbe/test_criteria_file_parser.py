"""Tests for ``parse_criteria_file()``, which reads the competency criteria file a course export writes."""
import json
import logging
import re
from typing import Any

import pytest
from opaque_keys.edx.keys import CourseKey

from openedx_learning.applets.cbe.criteria_file import (
    CRITERIA_FILE_VERSION,
    CriteriaFileError,
    FileCompetency,
    FileCriterion,
    parse_criteria_file,
    render_criteria_file,
)

COURSE_KEY = CourseKey.from_string("course-v1:Org1+Python100+Fall2026")
PAYLOAD = {"op": "gte", "scale": "percent", "value": 0.8}
REMOVE = object()


def _with_changes(base: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """Return ``base`` with ``changes`` applied; a value of ``REMOVE`` drops the key."""
    result = {**base, **changes}
    return {key: value for key, value in result.items() if value is not REMOVE}


def _criterion(**changes: Any) -> dict[str, Any]:
    """Return a valid criterion dict, with ``changes`` applied."""
    return _with_changes({
        "block_type": "sequential",
        "block_id": "s1",
        "rule": {"source": "rule_profile", "rule_type": "Grade", "rule_payload": PAYLOAD},
    }, changes)


def _group(**changes: Any) -> dict[str, Any]:
    """Return a valid group dict, with ``changes`` applied."""
    return _with_changes(
        {"name": "Essays", "ordering": 0, "logic_operator": "AND", "criteria": [_criterion()]}, changes,
    )


def _competency(**changes: Any) -> dict[str, Any]:
    """Return a valid competency dict, with ``changes`` applied."""
    return _with_changes({
        "taxonomy_export_id": "nursing-v1",
        "tag_external_id": "writing-poetry",
        "tag_value": "Writing Poetry",
        "root_logic_operator": None,
        "course_group": {"name": "Course level", "ordering": 0, "logic_operator": None, "groups": [_group()]},
    }, changes)


def _bytes(doc: Any) -> bytes:
    return json.dumps(doc).encode()


def _parse_counted(competencies: list[Any]) -> tuple[list[FileCompetency], int]:
    return parse_criteria_file(_bytes({"version": 1, "competencies": competencies}), COURSE_KEY)


def _parse(competencies: list[Any]) -> list[FileCompetency]:
    return _parse_counted(competencies)[0]


def test_parses_nested_file():
    competencies = _parse([_competency()])
    assert len(competencies) == 1
    competency = competencies[0]
    assert (competency.taxonomy_export_id, competency.tag_external_id) == ("nursing-v1", "writing-poetry")
    assert competency.root_logic_operator is None
    [group] = competency.course_group.groups
    assert (group.name, group.ordering, group.logic_operator) == ("Essays", 0, "AND")
    assert group.criteria == (FileCriterion(
        object_id="block-v1:Org1+Python100+Fall2026+type@sequential+block@s1", rule_type="Grade", rule_payload=PAYLOAD,
    ),)


def test_reads_what_render_criteria_file_writes():
    text = render_criteria_file([_competency(tag_value="Écrire")])
    assert len(parse_criteria_file(text.encode("ascii"), COURSE_KEY)[0]) == 1


def test_null_operators_and_empty_names_are_kept():
    course_group = {"name": "", "ordering": 0, "logic_operator": None, "groups": [_group(name="", logic_operator=None)]}
    competencies = _parse([_competency(course_group=course_group)])
    assert len(competencies) == 1
    competency = competencies[0]
    assert (competency.course_group.name, competency.course_group.logic_operator) == ("", None)
    [group] = competency.course_group.groups
    assert (group.name, group.logic_operator) == ("", None)


def test_unknown_keys_are_ignored():
    plain = _parse([_competency()])
    criterion = _criterion(extra=1)
    criterion["rule"]["extra"] = 2
    group = _group(extra=3, criteria=[criterion])
    course_group = {"name": "Course level", "ordering": 0, "logic_operator": None, "groups": [group], "extra": 4}
    doc = {"version": 1, "competencies": [_competency(extra=5, course_group=course_group)], "extra": 6}
    assert parse_criteria_file(_bytes(doc), COURSE_KEY) == (plain, 0)


@pytest.mark.parametrize("contents, reason", [
    (b"\xff\xfe not json", "the file is not valid JSON: "),
    (b"[]", "the top level of the file is not an object"),
    (b'{"competencies": []}', "'version' is missing or is not an integer"),
    (b'{"version": "1", "competencies": []}', "'version' is missing or is not an integer"),
    (b'{"version": true, "competencies": []}', "'version' is missing or is not an integer"),
    (b'{"version": 1.0, "competencies": []}', "'version' is missing or is not an integer"),
    (b'{"version": 0, "competencies": []}', "'version' is 0, but it must be at least 1"),
    (b'{"version": 1}', "'competencies' is missing or is not a list"),
    (b'{"version": 1, "competencies": {}}', "'competencies' is missing or is not a list"),
])
def test_unreadable_file_raises(contents, reason):
    with pytest.raises(CriteriaFileError, match=f"^{re.escape(reason)}"):
        parse_criteria_file(contents, COURSE_KEY)


def test_newer_version_raises():
    reason = (
        f"the file is version {CRITERIA_FILE_VERSION + 1}, "
        f"but this instance reads up to version {CRITERIA_FILE_VERSION}"
    )
    with pytest.raises(CriteriaFileError, match=f"^{re.escape(reason)}$"):
        parse_criteria_file(_bytes({"version": CRITERIA_FILE_VERSION + 1, "competencies": []}), COURSE_KEY)


def _rule(**changes: Any) -> dict[str, Any]:
    return _criterion(block_id="s2", rule=_with_changes(
        {"source": "rule_profile", "rule_type": "Grade", "rule_payload": PAYLOAD}, changes,
    ))


def _skip_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the INFO messages the parser logged."""
    return [
        r.getMessage() for r in caplog.records
        if r.name == "openedx_learning.applets.cbe.criteria_file" and r.levelno == logging.INFO
    ]


CRITERION_SKIP = "Skipping a criterion in the competency criteria file due to a failed parse: "
COMPETENCY_SKIP = "Skipping a competency in the competency criteria file due to a failed parse: "


@pytest.mark.parametrize("bad, reason", [
    ("not an object", "criterion is not an object"),
    (_criterion(block_id=REMOVE), "'block_id' is not a string"),
    (_criterion(block_id=7), "'block_id' is not a string"),
    (_criterion(rule=REMOVE), "'rule' is not an object"),
    (_rule(source="inherited"), "rule 'source' is not 'rule_profile' or 'override'"),
    (_rule(rule_payload=[1]), "'rule_payload' is not an object"),
    (_rule(rule_type=None), "'rule_type' is not a string"),
    (_criterion(block_id="a b"), "block type 'sequential' and block id 'a b' don't make a usage key"),
    (_criterion(block_id="s2", block_type="a b"), "block type 'a b' and block id 's2' don't make a usage key"),
])
def test_malformed_criterion_skips_only_itself(bad, reason, caplog):
    group = _group(criteria=[_criterion(block_id="s1"), bad, _criterion(block_id="s3")])
    course_group = {"name": "Course level", "ordering": 0, "logic_operator": None, "groups": [group]}
    with caplog.at_level(logging.INFO):
        competencies = _parse([_competency(course_group=course_group)])
    assert len(competencies) == 1
    competency = competencies[0]
    [parsed_group] = competency.course_group.groups
    assert [c.object_id.rsplit("@", 1)[-1] for c in parsed_group.criteria] == ["s1", "s3"]
    assert _skip_messages(caplog) == [CRITERION_SKIP + reason + " (in group 'Essays' of competency 'writing-poetry')"]


def _course_group(**changes: Any) -> dict[str, Any]:
    return _with_changes({"name": "Course level", "ordering": 0, "logic_operator": None, "groups": [_group()]}, changes)


LOGIC_OPERATOR_REASON = "'logic_operator' is missing or not 'AND', 'OR', or null"
ORDERING_REASON = "'ordering' is not an integer from 0 to 2147483647"


@pytest.mark.parametrize("bad, reason", [
    ("not an object", "competency is not an object"),
    (_competency(root_logic_operator="XOR"), "'root_logic_operator' is missing or not 'AND', 'OR', or null"),
    (_competency(root_logic_operator=REMOVE), "'root_logic_operator' is missing or not 'AND', 'OR', or null"),
    (_competency(taxonomy_export_id=None), "'taxonomy_export_id' is not a string"),
    (_competency(tag_external_id=None), "'tag_external_id' is not a string"),
    (_competency(course_group=[]), "group is not an object"),
    (_competency(course_group=_course_group(logic_operator="XOR")), LOGIC_OPERATOR_REASON),
    (_competency(course_group=_course_group(logic_operator=REMOVE)), LOGIC_OPERATOR_REASON),
    (
        _competency(course_group=_course_group(groups=[_group(name="x" * 256)])),
        f"group name {'x' * 50!r}... is 256 characters, longer than 255",
    ),
    (
        _competency(course_group=_course_group(groups=[_group(groups=[_group(name="Inner")])])),
        "group 'Essays' has child groups, which authoring can't create",
    ),
    (_competency(course_group=_course_group(groups=[_group(ordering=-1)])), ORDERING_REASON),
    (_competency(course_group=_course_group(groups=[_group(ordering=2147483648)])), ORDERING_REASON),
    (_competency(course_group=_course_group(groups=[_group(ordering=True)])), ORDERING_REASON),
    (_competency(course_group=_course_group(groups=[_group(ordering="0")])), ORDERING_REASON),
    (_competency(course_group=_course_group(groups="x")), "'groups' is not a list"),
    (_competency(course_group=_course_group(groups=[_group(criteria="x")])), "'criteria' is not a list"),
    (
        _competency(course_group=_course_group(
            groups=[_group(groups=[_group(groups=[_group(logic_operator="XOR")])])],
        )),
        LOGIC_OPERATOR_REASON,
    ),
])
def test_malformed_competency_skips_only_itself(bad, reason, caplog):
    competencies = [_competency(tag_external_id="a"), bad, _competency(tag_external_id="c")]
    with caplog.at_level(logging.INFO):
        parsed, skipped = _parse_counted(competencies)
    assert [c.tag_external_id for c in parsed] == ["a", "c"]
    assert skipped == 1
    context = "" if isinstance(bad, str) or bad["tag_external_id"] is None else " (competency 'writing-poetry')"
    assert _skip_messages(caplog) == [COMPETENCY_SKIP + reason + context]


DUPLICATE_SKIP = "Skipping a criterion in the competency criteria file due to a duplicate: "
S2_ID = "block-v1:Org1+Python100+Fall2026+type@sequential+block@s2"
LOWER_PAYLOAD = {"op": "gte", "scale": "percent", "value": 0.5}


@pytest.mark.parametrize("level", ["group", "course_level"])
def test_block_listed_twice_keeps_the_first_and_logs_the_rest(level, caplog):
    first = _criterion(block_id="s2")
    repeat = _criterion(block_id="s2", rule={"source": "override", "rule_type": "Grade", "rule_payload": LOWER_PAYLOAD})
    criteria = [_criterion(block_id="s1"), first, repeat, _criterion(block_id="s3")]
    if level == "group":
        course_group = _course_group(groups=[_group(criteria=criteria)])
        where = "group 'Essays'"
    else:
        course_group = _course_group(criteria=criteria)
        where = "the course-level criteria"
    with caplog.at_level(logging.INFO):
        competencies = _parse([_competency(course_group=course_group)])
    assert len(competencies) == 1
    competency = competencies[0]
    parsed = competency.course_group.groups[0].criteria if level == "group" else competency.course_group.criteria
    assert [c.object_id.rsplit("@", 1)[-1] for c in parsed] == ["s1", "s2", "s3"]
    assert parsed[1] == FileCriterion(object_id=S2_ID, rule_type="Grade", rule_payload=PAYLOAD)
    assert _skip_messages(caplog) == [
        DUPLICATE_SKIP + f"block {S2_ID} is listed more than once in {where} of competency 'writing-poetry', "
        "and only the first is kept.",
    ]


def test_deeply_nested_groups_skip_only_their_competency(caplog):
    depth = 600
    group = '{"name": "x", "ordering": 0, "logic_operator": null, "groups": %s}'
    nested = "[]"
    for _ in range(depth):
        nested = "[" + group % nested + "]"
    course_group = f'{{"name": "Course level", "ordering": 0, "logic_operator": null, "groups": {nested}}}'
    deep_competency = (
        '{"taxonomy_export_id": "nursing-v1", "tag_external_id": "deep", "tag_value": "Deep", '
        f'"root_logic_operator": null, "course_group": {course_group}}}'
    )
    contents = (
        f'{{"version": 1, "competencies": [{json.dumps(_competency(tag_external_id="a"))}, {deep_competency}, '
        f'{json.dumps(_competency(tag_external_id="c"))}]}}'
    ).encode()
    with caplog.at_level(logging.INFO):
        parsed, skipped = parse_criteria_file(contents, COURSE_KEY)
    assert [c.tag_external_id for c in parsed] == ["a", "c"]
    assert skipped == 1
    assert _skip_messages(caplog) == [COMPETENCY_SKIP + "its groups are nested too deeply to read (competency 'deep')"]


def test_deeply_nested_document_is_unreadable():
    with pytest.raises(CriteriaFileError, match="^the file is nested too deeply to read$"):
        parse_criteria_file(b'{"a":' * 100000, COURSE_KEY)


def test_malformed_course_level_criterion_log_names_its_list(caplog):
    course_group = _course_group(groups=[], criteria=[_criterion(block_id="s1"), _criterion(block_id=7)])
    with caplog.at_level(logging.INFO):
        competencies = _parse([_competency(course_group=course_group)])
    assert [c.object_id.rsplit("@", 1)[-1] for c in competencies[0].course_group.criteria] == ["s1"]
    assert _skip_messages(caplog) == [
        CRITERION_SKIP + "'block_id' is not a string (in the course-level criteria of competency 'writing-poetry')",
    ]
