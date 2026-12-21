"""
The competency criteria file format that a course export writes and a course import reads.

The file is JSON text with a top-level ``version``.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey, UsageKey

log = logging.getLogger(__name__)

CRITERIA_FILE_VERSION: int = 1
# The name never changes between format versions, because importers find the file by name.
COMPETENCY_CRITERIA_FILE_NAME: str = "competency_criteria.json"

_MAX_GROUP_NAME_LENGTH = 255
_MAX_ORDERING = 2147483647
_LOGGED_NAME_LENGTH = 50
_LOGIC_OPERATORS = ("AND", "OR", None)
_RULE_SOURCES = ("rule_profile", "override")


class CriteriaFileError(ValueError):
    """The criteria file can't be read as a whole."""


@dataclass(frozen=True, kw_only=True, slots=True)
class FileCriterion:
    """One rule on one block, as the file states it."""

    object_id: str
    rule_type: str
    rule_payload: dict[str, Any]


@dataclass(frozen=True, kw_only=True, slots=True)
class FileGroup:
    """One criteria group, with its children in file order."""

    name: str
    ordering: int
    logic_operator: str | None
    criteria: tuple[FileCriterion, ...]
    groups: tuple[FileGroup, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class FileCompetency:
    """One competency's criteria tree, as the file states it."""

    taxonomy_export_id: str
    tag_external_id: str
    root_logic_operator: str | None
    course_group: FileGroup


class _InvalidEntry(Exception):
    """An entry of the file doesn't follow the format; the message says how."""


def render_criteria_file(competencies: list[dict[str, Any]]) -> str:
    """Return the criteria file text for ``competencies``, in a stable key order."""
    return json.dumps({"version": CRITERIA_FILE_VERSION, "competencies": competencies}, indent=2, sort_keys=True)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_object(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _InvalidEntry(f"{what} is not an object")
    return value


def _require_str(entry: dict[str, Any], key: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str):
        raise _InvalidEntry(f"{key!r} is not a string")
    return value


def _require_logic_operator(entry: dict[str, Any], key: str) -> str | None:
    if key not in entry or entry[key] not in _LOGIC_OPERATORS:
        raise _InvalidEntry(f"{key!r} is missing or not 'AND', 'OR', or null")
    return entry[key]


def _parse_criterion(value: Any, course_key: CourseKey) -> FileCriterion:
    """Return the criterion ``value`` states, or raise ``_InvalidEntry``."""
    entry = _require_object(value, "criterion")
    block_type = _require_str(entry, "block_type")
    block_id = _require_str(entry, "block_id")
    rule = _require_object(entry.get("rule"), "'rule'")
    if rule.get("source") not in _RULE_SOURCES:
        raise _InvalidEntry("rule 'source' is not 'rule_profile' or 'override'")
    rule_type = _require_str(rule, "rule_type")
    rule_payload = _require_object(rule.get("rule_payload"), "'rule_payload'")
    try:
        object_id = str(course_key.make_usage_key(block_type, block_id))
        # make_usage_key() alone accepts a block_type such as "" or "a b", so check the key it built.
        UsageKey.from_string(object_id)
    except InvalidKeyError as exc:
        raise _InvalidEntry(f"block type {block_type!r} and block id {block_id!r} don't make a usage key") from exc
    return FileCriterion(object_id=object_id, rule_type=rule_type, rule_payload=rule_payload)


def _parse_criteria(
    entries: list[Any], course_key: CourseKey, list_label: str, competency: str,
) -> tuple[FileCriterion, ...]:
    """
    Return the criteria in ``entries``, skipping and logging each one that doesn't follow the format.

    Of several criteria for one block, only the first is kept, as authoring allows one rule per block in a group.
    The log of each dropped criterion names the list with ``list_label``, such as ``"group 'Essays'"`` or
    ``"the course-level criteria"``, and the competency with ``competency``, its ``tag_external_id``.
    """
    criteria: dict[str, FileCriterion] = {}
    for entry in entries:
        try:
            criterion = _parse_criterion(entry, course_key)
        except _InvalidEntry as exc:
            log.info(
                "Skipping a criterion in the competency criteria file due to a failed parse: %s "
                "(in %s of competency %r)",
                exc, list_label, competency,
            )
            continue
        if criterion.object_id in criteria:
            log.info(
                "Skipping a criterion in the competency criteria file due to a duplicate: block %s is listed "
                "more than once in %s of competency %r, and only the first is kept.",
                criterion.object_id, list_label, competency,
            )
        else:
            criteria[criterion.object_id] = criterion
    return tuple(criteria.values())


def _optional_list(entry: dict[str, Any], key: str) -> list[Any]:
    value = entry.get(key, [])
    if not isinstance(value, list):
        raise _InvalidEntry(f"{key!r} is not a list")
    return value


def _parse_group(value: Any, course_key: CourseKey, competency: str, *, course_level: bool = False) -> FileGroup:
    """
    Return the group ``value`` states, with everything below it, or raise ``_InvalidEntry``.

    ``competency`` is the competency's ``tag_external_id``, and ``course_level`` is true when ``value`` is its
    course-level group. Both are used only to name the list in the log of a dropped criterion.
    """
    entry = _require_object(value, "group")
    name = _require_str(entry, "name")
    if len(name) > _MAX_GROUP_NAME_LENGTH:
        raise _InvalidEntry(
            f"group name {name[:_LOGGED_NAME_LENGTH]!r}... is {len(name)} characters, "
            f"longer than {_MAX_GROUP_NAME_LENGTH}"
        )
    ordering: Any = entry.get("ordering")
    if not _is_int(ordering) or not 0 <= ordering <= _MAX_ORDERING:
        raise _InvalidEntry(f"'ordering' is not an integer from 0 to {_MAX_ORDERING}")
    logic_operator = _require_logic_operator(entry, "logic_operator")
    child_entries = _optional_list(entry, "groups")
    criterion_entries = _optional_list(entry, "criteria")
    list_label = "the course-level criteria" if course_level else f"group {name!r}"
    return FileGroup(
        name=name,
        ordering=ordering,
        logic_operator=logic_operator,
        criteria=_parse_criteria(criterion_entries, course_key, list_label, competency),
        groups=tuple(_parse_group(child, course_key, competency) for child in child_entries),
    )


def _parse_competency(value: Any, course_key: CourseKey) -> FileCompetency:
    """Return the competency ``value`` states, or raise ``_InvalidEntry``."""
    entry = _require_object(value, "competency")
    taxonomy_export_id = _require_str(entry, "taxonomy_export_id")
    tag_external_id = _require_str(entry, "tag_external_id")
    root_logic_operator = _require_logic_operator(entry, "root_logic_operator")
    course_group = _parse_group(entry.get("course_group"), course_key, tag_external_id, course_level=True)
    for group in course_group.groups:
        if group.groups:
            raise _InvalidEntry(f"group {group.name!r} has child groups, which authoring can't create")
    return FileCompetency(
        taxonomy_export_id=taxonomy_export_id,
        tag_external_id=tag_external_id,
        root_logic_operator=root_logic_operator,
        course_group=course_group,
    )


def _load_document(contents: bytes) -> list[Any]:
    """Return the ``competencies`` list of ``contents``, or raise ``CriteriaFileError``."""
    try:
        document = json.loads(contents)
    except ValueError as exc:
        raise CriteriaFileError(f"the file is not valid JSON: {exc}") from exc
    except RecursionError as exc:
        raise CriteriaFileError("the file is nested too deeply to read") from exc
    if not isinstance(document, dict):
        raise CriteriaFileError("the top level of the file is not an object")
    version: Any = document.get("version")
    if not _is_int(version):
        raise CriteriaFileError("'version' is missing or is not an integer")
    if version < 1:
        raise CriteriaFileError(f"'version' is {version}, but it must be at least 1")
    if version > CRITERIA_FILE_VERSION:
        raise CriteriaFileError(
            f"the file is version {version}, but this instance reads up to version {CRITERIA_FILE_VERSION}"
        )
    competencies = document.get("competencies")
    if not isinstance(competencies, list):
        raise CriteriaFileError("'competencies' is missing or is not a list")
    return competencies


def _log_skipped_competency(entry: Any, reason: object) -> None:
    """Log that the competency ``entry`` was skipped for ``reason``, naming it when it has a ``tag_external_id``."""
    tag_external_id = entry.get("tag_external_id") if isinstance(entry, dict) else None
    context = f" (competency {tag_external_id!r})" if isinstance(tag_external_id, str) else ""
    log.info("Skipping a competency in the competency criteria file due to a failed parse: %s%s", reason, context)


def parse_criteria_file(contents: bytes, course_key: CourseKey) -> tuple[list[FileCompetency], int]:
    """
    Return the competencies in the criteria file ``contents``, in file order, and how many competencies were skipped.

    Block ``object_id`` values are usage keys built under ``course_key``. Unknown keys are ignored.

    Raise ``CriteriaFileError`` if the file can't be read as a whole: it isn't JSON, it is nested too deeply to
    read, its top level or ``version`` or ``competencies`` is malformed, or its ``version`` is newer than this
    instance reads.
    A competency that doesn't follow the format at any depth of its group tree, whose groups are nested too deeply
    to read, or that has a group nested inside one of the course-level group's groups, is skipped and logged at
    info, and counted in the number returned. A criterion that doesn't follow the format, or repeats a block
    already in its list, is skipped and logged on its own. Its competency is kept, so it doesn't add to the number
    returned.
    """
    parsed: list[FileCompetency] = []
    skipped = 0
    for entry in _load_document(contents):
        try:
            parsed.append(_parse_competency(entry, course_key))
        except _InvalidEntry as exc:
            _log_skipped_competency(entry, exc)
            skipped += 1
        except RecursionError:
            _log_skipped_competency(entry, "its groups are nested too deeply to read")
            skipped += 1
    return parsed, skipped
