.. _openedx-learning-adr-0009:

9. How should a course import read its competency criteria?
===========================================================

Status
------
Proposed.

Context
-------
:ref:`openedx-learning-adr-0008` defines the competency criteria file that a course export writes. It left to
`openedx-core#696 <https://github.com/openedx/openedx-core/issues/696>`__ the parser's API, whether an import replaces
or merges, the comparison between the file's rule and the destination's profile, and how to handle groups deeper
than authoring makes.

A course import runs in openedx-platform, which calls openedx-core after it imports ``tags.csv``. By then the blocks
carry their tags again, and the competency criteria are the one thing still missing. The importer must also fit what
authoring already enforces. Archiving a criterion, or a group other than the root, is permanent
(:ref:`openedx-learning-adr-0002`, Decision 2), and an archived criterion keeps blocking a re-add in the same group
(`openedx-core#717 <https://github.com/openedx/openedx-core/issues/717>`__).
Authoring puts every criterion in a group directly under the course-level group, and the authoring UI, the leaf-group
checks, and ``get_courses_with_live_criteria()`` assume that.

The reading rules are on the format page, :doc:`../competency_criteria_file`.

Decision
--------

1. **Core parses, the platform passes bytes.** ``import_competency_criteria_for_course(course_key, contents)`` in
   ``openedx_learning.api`` takes the file's raw bytes and does the parsing, matching, and writing. The platform never
   reads the format, so a format change needs no platform change. The function takes no user and does no permission
   check, like the export. An unreadable file, a newer ``version``, or an unknown course run logs one warning and
   imports nothing, so a bad file can't fail the whole course import. A competency or a rule that doesn't follow
   the format or can't be imported is skipped and logged at info level. Any other error propagates.

2. **Merge, not replace.** The import adds what the run lacks and never changes or removes an existing group or rule,
   except that it makes an archived root live again. A rule is matched by its competency and block. The file's group
   goes to the one group of the run, directly under the course-level group, that already holds a rule for a block it
   names, or to a new group when none does. When two or more groups match, the file group is skipped and logged,
   because adding to either one could change what the other asks of the learner. A rule deleted from the run counts
   as missing once its block carries the competency's tag again, unless its file group is skipped that way. A
   re-import of the same file changes nothing.

3. **The threshold follows the file's values, not its ``source``.** A rule uses the profile that applies to the
   competency's taxonomy on the destination when the file's rule type and payload equal the profile's. Otherwise it
   carries them as an override, if the destination accepts them. The destination's default can differ from the
   source's, so comparing values keeps the threshold the author saw and still uses a profile where one fits.

4. **Only the shapes authoring can make.** The format allows three things authoring never makes, and the import
   doesn't make them either:

   - A rule directly on the course-level group gets a new group of its own, as ``associate_competency_criterion()``
     makes one when no group is given. A lone rule and a group holding only that rule mean the same to their parent.
   - A group nested inside one of the course-level group's groups makes the parser skip the whole competency and log
     why. Groups of one tier can't express "s1 and (s2 or s3)" in general, and dropping the nested group would make
     mastery easier to reach. The authoring API refuses a shape it can't handle rather than reshaping it, and this
     is the import's equivalent.
   - Of several rules for one block in the same list of criteria, only the first is kept and each other one is
     logged. The same block in two different groups is allowed, and gets two rules. Authoring makes no second rule
     for a block in a group, and nothing in the database stops one.

   The first two depart from the ticket's Technical Details, which suggested creating those rules where the file puts
   them. Rules created there would count for grading, yet authors could neither see nor edit them, and
   ``get_courses_with_live_criteria()`` could not see them either.

5. **An archived counterpart blocks the group that holds it.** If the file's rule belongs in the group that already
   holds an archived rule for the same block, it is skipped and logged, as #717 does for authoring. A rule that
   lands in a different group or a new one is created fresh. The architect decided this on #696 on 2026-12-15
   (`comment <https://github.com/openedx/openedx-core/issues/696#issuecomment-7745560108>`__), and the ticket's
   scenario was updated to match.

6. **One transaction per competency, with locks.** Each competency is imported in its own ``transaction.atomic()``,
   which takes the ``Tag`` row lock and then the ``CompetencyCourseRun`` row lock, the order
   ``associate_competency_criterion()`` uses. The ``atomic()`` block is durable (``durable=True``), which Django
   refuses to open inside another transaction, so a call inside one raises ``RuntimeError`` instead of holding the
   locks of every competency in the file until that transaction ends.
   ``create_competency_criterion()`` takes the Tag lock itself, and the caller must hold the course-run lock for the
   containment check, so both are required. They serialize check-then-act steps that no database constraint covers.
   The unit is one competency because the Tag lock covers every course that uses the competency, and a whole-file
   transaction would hold all of them for the whole import. A failure partway leaves the earlier competencies
   imported, which is safe because a re-import adds only what is missing. This departs from the ticket's suggestion
   of one transaction with no row locks.

Consequences
------------

- The import is safe to run again. A repeated import, or one into a run that was edited meanwhile, adds only what
  is missing.
- A rule with a different threshold is not corrected, and the import logs the difference. An archived rule keeps
  blocking its group. A rule deleted from the destination is added again by a re-import only once its block carries
  the competency's tag again, which deleting the rule can remove, and not if its file group matches two or more
  groups of the run and is skipped.
- A file with a nested group loses its whole competency, and the log says why.
- A file group whose blocks are spread over several groups of the run adds nothing.
- A run that gets criteria twice from different files may hold two rules for one block in different groups, as
  authoring allows.
- The import depends on the blocks' tags already being in place, so it runs after the tags import.

Rejected Alternatives
---------------------

1. **Replace the run's criteria with the file's.** It would archive or delete rules that authors edited after the
   course was created, and it would need to decide what happens to learner status. Merging gives a re-import and a
   first import the same behavior.

2. **Replace only when no learner status exists.** It gives two behaviors that depend on data an importer can't see
   at a glance, so the same file would give different results in two runs. It also still discards an author's edits
   to a course with no learners yet.

3. **A ``COURSE_IMPORT_COMPLETED`` receiver in core.** The event carries only the course key, not the file. In
   production ``send_event`` only logs a receiver's error, so a failure couldn't fail the import. The event's other
   receivers would also look for the criteria before they were in place. A direct call in the platform's import
   avoids all three.

4. **One transaction for the whole file.** It would hold every listed competency's Tag lock, across all courses, for
   the whole import.

5. **Create every shape where the file puts it, and teach ``get_courses_with_live_criteria()`` to count criteria at
   any depth.** Authors still couldn't see or edit those rules, and the check would need a walk for each tier of the
   tree.

Changelog
---------

- 2026-12-18: Proposed.
