# MSM script format: sections and their ids

The section ids are public: the ai-plugins skills, the VS Code extension
(`REST_SECTION = "180"`, Section 160 for diagrams), the docs and every
user's scripts name them. This document states what each id is for and the
rules for adding one. `tests/unit/test_script_format.py` reads the table
below and checks the templates in `templates/scripts/` against it, so a
template change that breaks a rule fails the tests.

A section begins with a comment banner and runs to the next one:

```text
-- #############################################################################
-- MSM Section 140: Non-idempotent Schema Objects
-- -----------------------------------------------------------------------------
-- CREATE TABLE statements and standard INSERTs.
-- #############################################################################
```

Text before the first banner is the pseudo-section `license`. The exact
grammar is in [Section banners](#section-banners) below.

## Script kinds

| Template | Script | Kind id |
| --- | --- | --- |
| `schema_next.sql` | development script, `development/<file>_next.sql` | 000 |
| `schema_a.b.c.sql` | version file, `releases/versions/<file>_<v>.sql` | 001 |
| `schema_x.y.z_to_a.b.c.sql` | update script, `releases/updates/<file>_<from>_to_<to>.sql` | 002 |
| `schema_deployment_a.b.c.sql` | deployment script, `releases/deployment/<file>_deployment_<v>.sql` | 003 |

## Id ranges

| Range | Used for | Scripts |
| --- | --- | --- |
| `0xx` | the script's kind (000 to 003) and the session setup (010) | all |
| `1xx` | creating the schema in its version's state | development, version, deployment |
| `2xx` | updating a schema from one release to the next | update |
| `3xx` | deployment machinery: what a deployment gathers from the `1xx` of its version and the `2xx` of every update script | deployment |
| `9xx` | the schema version, and restoring the session | all |

## The ids

Columns: **dev** = development script, **ver** = version file,
**upd** = update script, **dep** = deployment script. **Runs** is how the
section's statements are run in a deployment: top level (`DELIMITER %%`
allowed), or inside a procedure msm generates (no `DELIMITER`, and no
statement a stored routine cannot run). **Goes to** is the deployment
section a version's or an update script's section is copied into; empty
where none is.

| Id | Title | dev | ver | upd | dep | Runs | Goes to | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 000 | Database Schema Development Script | x | | | | | | kind header |
| 001 | Database Schema Create Script | | x | | | | | kind header |
| 002 | Database Schema Update Script | | | x | | | | kind header |
| 003 | Database Schema Deployment Script | | | | x | | | kind header |
| 010 | Server Variable Settings | x | x | x | x | top level | | deployments have the template's |
| 110 | Database Schema Creation | x | x | | x | top level | 110 | |
| 120 | Database Schema Version Creation Indication | x | x | | | top level | | version 0.0.0 while creating; deployments do it in 340 |
| 130 | Creation of Helpers | x | x | | | top level | 330 | |
| 140 | Non-idempotent Schema Objects | x | x | | | procedure | 340 | `msm_create_<v>` |
| 150 | Idempotent Schema Objects | x | x | | x | top level | 150 | runs in full on every deployment |
| 160 | Schema Diagrams | x | x | | x | top level | 160 | written by msm only |
| 170 | Authorization | x | x | | | procedure | 370 | `msm_auth_<v>`, runs on every deployment |
| 180 | REST Service Definition | x | x | | x | top level | 180 | runs in full on every deployment |
| 190 | Removal of Helpers | x | x | | | top level | 390 | |
| 220 | Database Schema Version Update Indication | | | x | | top level | | deployments do it in 340 |
| 230 | Creation of Update Helpers | | | x | | top level | 330 | |
| 240 | Non-idempotent Schema Object Changes and DROPs | | | x | | procedure | 340 | `msm_update_<from>_to_<to>` |
| 260 | Removal of PROCEDUREs and FUNCTIONs | | | x | | top level | 360 | |
| 270 | Authorization | | | x | | procedure | 370 | `msm_auth_<from>_to_<to>` |
| 280 | Removal of REST Endpoints | | | x | | top level | 380 | written by `prepareRelease` |
| 290 | Removal of Update Helpers | | | x | | top level | 390 | |
| 330 | Creation of Helpers | | | | x | top level | | |
| 340 | Non-Idempotent Deployment Procedures | | | | x | top level | | `msm_create_or_update()` and the procedures it calls |
| 360 | Removal of PROCEDUREs and FUNCTIONs | | | | x | top level | | |
| 370 | Authorization | | | | x | top level | | `msm_auth()`: every update's 270, then 170 |
| 380 | Removal of REST Endpoints | | | | x | top level | | |
| 390 | Removal of Helpers | | | | x | top level | | every update's 290, then 190 |
| 910 | Database Schema Version | x | x | x | x | top level | | the version VIEW; the update script calls it Database Schema Version Definition |
| 920 | Server Variable Restoration | x | x | x | x | top level | | |

## Rules

- **Pairing.** A deployment section `3NN` gathers Section `2NN` of every
  update script on the way (`MSM-LOOP-START:UPDATABLE-VERSIONS` blocks) and
  Section `1NN` of the target version, unless that `1xx` section is
  idempotent: those run in the deployment under their own id (110, 150, 160,
  180), so 360 and 380 gather only 260 and 280.
  A deployment template placeholder `${section_NNN_…}` therefore sits in
  Section `NNN` or in Section `3` + the last two digits of `NNN`.
- **Order.** In development scripts, version files and update scripts the
  ids ascend. A deployment script lists its sections in the order they run,
  which is the order of the deployment template: 110, helpers, the
  create-or-update procedures, routine removals, 150, 160, authorization,
  REST removals, 180, helper removals.
- **Never reused.** An id that is removed stays retired. Retired: 250
  (Idempotent Schema Object Changes, removed 2026-10; old update scripts
  keep theirs, and msm ignores it).
- **New sections** take a free id in the range of their script kind, between
  the ids of the sections they run between, and a deployment counterpart
  under the pairing rule if they reach a deployment. Ids are spaced by 10 so
  there is room: data migration helpers that must run between 240 and 260
  would be 250's neighbour, 245 or 255, never 250 itself.
- **160** stays between 150 and 170, although msm writes it and the
  sections around it are hand-written: it runs after the objects it
  describes exist, and moving it would change an id every project and
  client knows.

## Section banners

A **banner** is, every line at column 0:

```text
line 1:   "-- " followed by one or more "#", nothing else but trailing blanks
line 2:   "-- MSM Section " <id> ":" then a blank and <title>, or the line's end
          <id>    = exactly three digits
          <title> = the rest of the line, trimmed; may be empty
                    ("-- MSM Section 140:Tables" is no banner)
lines 3+: zero or more description lines, each "--" followed by a blank or
          the end of the line (the "-- ---…" rule line is one of them)
last:     "-- " followed by one or more "#", nothing else but trailing blanks
```

- A banner starts a section that runs to the character before the next
  banner's first line, or to the end of the script. Text before the first
  banner is the pseudo-section `license`.
- The closing line holds `#` only: a description line such as
  `-- # note` does not end the banner.
- An indented banner, one with a two- or four-digit id, or one with a line
  that fits none of the rules above (`--x`, a blank line) is no banner; its
  lines are text of the section around it. Trailing blanks are allowed on
  every line.
- **Ids are unique** within a script: msm refuses a script that has one
  twice ("MSM Section 140 appears twice, at lines 61 and 212."), as writing
  it back would lose one of the two bodies.
- **Ids ascend** in every script but a deployment script; msm refuses one
  that does not ("MSM Section 150 comes before 140"). A deployment script
  is told by its first section, its kind `003`, and has the template's
  order. An included file holds no banners (a breakout file's header is
  none, see below).
- **Line breaks**: `\n`, `\r\n` or a lone `\r` (as Python's text mode and
  LSP count them, so a line ending in `\r\r\n` is followed by an empty
  line). msm reads any and **writes `\n`**, so a CRLF script becomes LF on
  its first write by msm.
- **Inside a string literal, a block comment or a routine body**, or after a
  statement that is not closed, a banner-shaped comment is a banner to msm
  and the VS Code extension, which read lines, and none to lsp-server, which
  tokenizes the SQL. Where a `mariadb-lsp` with the outline's `sections` is
  at hand, msm refuses such a development script: when it makes the schema
  snapshot (so every release) and in `msm.set.sectionSqlContent`, before
  anything is written ("Line 212 of `x_next.sql` looks like the banner of
  MSM Section 150, but the SQL parser reads it as part of a statement …").
  Without one, msm's own reading is taken.
- **The templates hold no example SQL**: a commented-out example in a
  `/* … */` block, with the schema name rendered into it, was ended early by
  a name with `/*<msm:…>*/` placeholders. Projects created with such
  examples keep them as comments.
- The header of a breakout file (`development/sections/*.sql`, a `-- ---…`
  line, then `-- MSM Section <id>: <title>`) is **not a banner**: it has no
  `-- ###` lines. lsp-server takes it as a marker line, so it never becomes
  a statement's leading comment; msm's section reader ignores it.
- msm writes banners with one function and reads them with one reader,
  both in `lib/script_format.py` (`banner`, `get_script_sections`). The cases above are
  fixtures in [`tests/fixtures/sections/`](../tests/fixtures/sections/),
  which the VS Code extension and lsp-server copy and run too.

### Other markers

- `-- ### MSM-LOOP-START:UPDATABLE-VERSIONS[(indent=N)]` / `-- ### MSM-LOOP-END:UPDATABLE-VERSIONS`:
  the deployment template only; the lines between are repeated once per
  update script on the way.
- `-- ### MSM-UPDATE-STEP-START <from> <to>` / `-- ### MSM-UPDATE-STEP-END <from> <to>`:
  in generated deployment scripts, around each `msm_update_*` body (these
  two may be indented).
- `/*<msm:name>*/`: a substitution placeholder, replaced on deployment.
- `SOURCE '<path>'[a:b];`: an include, specified in lsp-server's
  `docs/plans/source-includes.md`.
