Competency criteria file format
===============================

A course export can carry one course run's competency criteria as a JSON file. This page is the reference for
that file: where it comes from, every key it holds, and how its version changes.

The criteria tree
-----------------

Skip this if you know the CBE criteria model.

Each competency is a tag in a competency taxonomy, and its criteria form a tree of groups:

- One **root group** per competency, shared by every course run that has criteria for it.
- One **course-level group** per course run, directly under the root.
- Any number of **child groups** below the course-level group.
- **Criteria**, each in one group. A criterion is a rule on one tagged block of the course. Its rule comes either
  from a shared **rule profile** or from an override on the criterion itself.

A group's ``logic_operator`` says how its children combine: ``AND`` or ``OR``. It may be ``null``, and a reader
treats ``null`` as OR, as the model does.

The file holds, for each competency, the root's operator and the run's course-level group with everything under it.

Where the file comes from
-------------------------

``export_competency_criteria_for_course(course_key, object_ids)`` in ``openedx_learning.api`` builds the file's
text. ``object_ids`` is any iterable of strings, read once: the ``ObjectTag.object_id`` strings of the objects in
the export, as tagging stores them (``str(usage_key)`` for a block). Ids that are not usage keys, such as the
course key, are ignored.
The function returns ``None`` when the course run is unknown, or when nothing is left to record once the items
listed in :ref:`openedx-learning-adr-0008` are left out. The caller then writes no file.

The file is named ``competency_criteria.json`` (``COMPETENCY_CRITERIA_FILE_NAME``). openedx-platform's course export
is meant to write it next to ``tags.csv`` in the archive.

The text is ASCII JSON, written with ``json.dumps(document, indent=2, sort_keys=True)``, so non-ASCII characters
appear as ``\uXXXX`` escapes.

No taxonomy or tag definitions travel in the archive, and the criteria file follows the same rule, as ``tags.csv``
does. It refers to taxonomies and tags by the identifiers that the taxonomy export writes, so an importer imports
the taxonomies first and then looks each competency up.

How a course import reads the file
----------------------------------

``import_competency_criteria_for_course(course_key, contents)`` in ``openedx_learning.api`` reads the file into the
course run ``course_key`` names. ``contents`` is the file's raw bytes. openedx-platform's course import calls it after
it imports ``tags.csv``, and never parses the file.

The import only adds. It never changes or removes an existing group or rule, never changes learner status, and never
changes a Tag. It doesn't tag blocks, except that it can re-add a tag removed from a block while the import runs. The
one existing row it changes is an archived root group, which it makes live again. It does no permission check. The
reasons are in :ref:`openedx-learning-adr-0009`.

Lookups
~~~~~~~

- A competency is found by its ``taxonomy_export_id``, which must name a live competency taxonomy, and then by its
  ``tag_external_id`` within that taxonomy, ignoring case. A tag exported without an ``external_id`` is written by
  its id, which the destination's taxonomy import stores as the ``external_id``.
- A block is the usage key made from ``block_type`` and ``block_id`` under the destination course run.

What is skipped
~~~~~~~~~~~~~~~

Each skip is logged at info level, except that a present rule whose threshold equals the file's is skipped silently.
The import ends with one info line that counts the groups and rules it created
and the competencies it skipped. The count includes the competencies the parser drops before the import resolves
the rest: one that doesn't follow the format, has a nested group, or is nested too deeply to read.

A competency is skipped whole when:

- no live competency taxonomy has that ``taxonomy_export_id``, or the taxonomy takes free text, or it has no tag with
  that ``tag_external_id``, or the tag is archived;
- the file lists the same tag more than once, in which case every entry for it is skipped;
- it doesn't follow the format: a missing or mistyped key, a group name longer than 255 characters, an ``ordering``
  outside 0 to 2147483647, or a ``logic_operator`` that is not ``"AND"``, ``"OR"``, or ``null``;
- it has a group nested inside one of the course-level group's groups, which authoring can't create;
- its groups are nested too deeply for the parser to read;
- the run's course-level group for it is archived;
- a tag above or below it in the taxonomy already has a live rule in the run. This includes a tag the same import
  has just added rules for.

A single rule is skipped when:

- it doesn't follow the format, such as a ``block_type`` and ``block_id`` that don't make a usage key;
- its block is listed more than once in the same list of criteria, meaning the course-level group's own criteria or
  one group's criteria. Only the first is kept, because authoring never makes two rules for one block in a group;
- the run already has a live rule for its block (see "Present" below);
- its block doesn't carry the competency's tag through an unarchived ``ObjectTag``;
- the group it would join already holds an archived rule for the block, or another group of the file has already
  added the block to that group. An archived rule in any other group doesn't block it;
- it needs an override and the destination refuses it, for instance because the rule type has no defined payload
  shape yet.

A group with no rule left to add is not created, and a competency with nothing left to add creates nothing, not even
its course-level group.

Present
~~~~~~~

A rule is present when the run has a live rule for the same block in any live group of that competency, at any depth.
A rule is live when its own ``archived`` flag is false. The archived flag of its ``ObjectTag`` is not read. A present
rule is never changed, even when its threshold differs from the file's. The import logs the difference.

A block may have rules in two groups of one competency, as authoring allows when the second group is chosen
explicitly. So a block that the file lists in two groups, or in a group and in the course-level criteria, gets a
rule in each on a first import. A re-import then finds that block in two groups of the run, so each file group that
lists that block is skipped whole, along with its other missing rules (see "Which group a rule goes in").

Which group a rule goes in
~~~~~~~~~~~~~~~~~~~~~~~~~~

Authoring keeps every rule in a group directly under the course-level group, and the import does the same. For each
group of the file, it looks for the groups of the run that are directly under the course-level group and hold a live
rule for a block the file group names:

- With exactly one match, the missing rules are added to it. The matched group keeps its own name, operator, and
  ordering, and the import logs when its name or operator differs from the file's.
- With no match, a new group is created with the file group's name and ordering, and its operator, or ``OR`` when the
  file's operator is ``null``, as authoring does.
- With two or more matches, the file group is skipped whole. This also happens on a re-import when the same block
  has rules in two groups of the run, which authoring allows.

For example, an author has already built two groups in the run:

.. code-block:: text

   course-level group
   ├── G1: [s1]
   └── G2: [s2]

The file has one group, "Essays", with rules for s1, s2, and s3. Both G1 and G2 hold a rule for a block "Essays"
names, so the import can't tell which one "Essays" corresponds to. Adding s3 to either would change what that group
asks of the learner, so "Essays" is skipped whole: s3 is not added anywhere, and the log names both groups.

The same skip can follow from the import itself. Take a file with group "A" for s1 and s2 and group "B" for s1 and
s3. The first import creates:

.. code-block:: text

   course-level group
   ├── A: [s1, s2]
   └── B: [s1, s3]

On a re-import, file group "A" matches the run's A, which holds s1 and s2, and also B, which holds s1. So "A" is
skipped, and "B" is skipped the same way. When nothing has changed, that costs nothing. But if an author deleted
s2's rule from A in the meantime, the re-import doesn't add it back.

Only the blocks a file group lists directly decide the match. The rules a file puts on the course-level group itself
are not matched against any group. Each one that is not present goes into a new group of its own, with an empty name,
ordering 0, and the ``OR`` operator, as authoring does when it adds a criterion without a group.

How the threshold is chosen
~~~~~~~~~~~~~~~~~~~~~~~~~~~

The file's ``source`` is not used to choose. The rule uses the profile that applies to the competency's taxonomy on
the destination (in the MVP, the instance-wide default) when the file's ``rule_type`` and ``rule_payload`` equal the
profile's. Otherwise it carries the file's values as an override, if the destination accepts them.

The course-level group and the root
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

They are created only when there is something to add to them. A new root takes the file's ``root_logic_operator``, and
a new course-level group takes the course group's ``logic_operator`` and the name authoring gives it. An existing one
keeps its own values, and the import logs it when its operator differs from the file's, where a null operator counts
as ``OR``. An archived root is made live again, and only when a rule is added. An archived course-level group is not
made live again, and its competency is skipped.

Errors
~~~~~~

``import_competency_criteria_for_course()`` logs one warning and imports nothing when the bytes are not JSON, when the
top level is not an object, when ``version`` or ``competencies`` is missing or malformed, when ``version`` is newer
than ``CRITERIA_FILE_VERSION``, when the file is nested so deeply that it can't be read, or when the course run is
unknown. Keys it does not know are ignored.

It imports each competency in its own transaction, so a failure that is not one of the skips above propagates and
rolls back only that competency. Competencies imported before it stay, the ones after it are not attempted, the
summary line is not logged, and a second import adds the rest. If the caller of
``import_competency_criteria_for_course()`` already has a database transaction open, for example inside its own
``transaction.atomic()`` block, the function raises ``RuntimeError`` when it reaches the first competency to import,
and imports nothing.

Keys
----

Top level
~~~~~~~~~

``version``
   Integer. The file format version, currently ``1``.

``competencies``
   List of competency objects, one for each competency tag that has criteria in the course run.

Competency
~~~~~~~~~~

``taxonomy_export_id``
   String. The ``export_id`` of the competency taxonomy that the tag belongs to.

``tag_external_id``
   String. The identifier that the taxonomy export writes for the tag: its ``external_id``, or its id when
   ``external_id`` is blank. An importer looks the tag up by this value after importing the taxonomy.

``tag_value``
   String. The tag's value. For readers only; an importer does not match on it.

``root_logic_operator``
   ``"AND"``, ``"OR"``, or ``null``. The logic operator of the competency's root group.

``course_group``
   Group object. The course run's course-level group.

Group
~~~~~

``name``
   String, and it may be empty. For the course-level group, a label generated from the competency's value and the
   course run's title and cut to the length of the name column (255 characters). The importer ignores that name and
   names the group the way authoring does. For a group below it, a real name, which the importer restores as written
   when it creates the group. The root's name is not in the file.

``ordering``
   Integer. The value as stored. A reader may restore it and must not depend on it beyond that.

``logic_operator``
   ``"AND"``, ``"OR"``, or ``null``, read as described in `The criteria tree`_.

``groups``
   Optional list of child group objects. Absent when the group has none.

``criteria``
   Optional list of criterion objects. Absent when the group has none.

Criterion
~~~~~~~~~

``block_type``
   String. The block type of the tagged block, such as ``sequential``.

``block_id``
   String. The block id of the tagged block within the course run.

``rule``
   Object with three keys. ``source`` is ``"rule_profile"`` when the criterion uses a rule profile (in the MVP, the
   instance-wide default), or ``"override"`` when it carries its own rule. ``rule_type`` is the rule type, such as
   ``"Grade"``. ``rule_payload`` is the rule's JSON payload, written verbatim.

Versioning
----------

``version`` is bumped for any change that an older importer would misread. An importer must read every older
version, and skip a newer one whole. The file name never changes between versions, so an importer finds the file
by name and then reads ``version``.

Decisions
---------

The decisions behind this format and the alternatives considered are recorded in
:ref:`openedx-learning-adr-0008`. Those behind the import are in :ref:`openedx-learning-adr-0009`.

Example
-------

The output of the real function for one competency whose course-level group holds one group with one criterion.

.. code-block:: json

   {
     "competencies": [
       {
         "course_group": {
           "groups": [
             {
               "criteria": [
                 {
                   "block_id": "s1",
                   "block_type": "sequential",
                   "rule": {
                     "rule_payload": {
                       "op": "gte",
                       "scale": "percent",
                       "value": 0.8
                     },
                     "rule_type": "Grade",
                     "source": "rule_profile"
                   }
                 }
               ],
               "logic_operator": "AND",
               "name": "Essays",
               "ordering": 0
             }
           ],
           "logic_operator": null,
           "name": "Writing Poetry \u2014 Python100",
           "ordering": 0
         },
         "root_logic_operator": null,
         "tag_external_id": "writing-poetry",
         "tag_value": "Writing Poetry",
         "taxonomy_export_id": "nursing-v1"
       }
     ],
     "version": 1
   }
