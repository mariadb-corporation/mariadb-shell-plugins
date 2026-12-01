# MSM section banner fixtures

The cases of the section banner grammar in
[`docs/script-format.md`](../../../docs/script-format.md) ("Section banners").
msm checks itself against them (`tests/unit/test_section_banners.py`). The
VS Code extension and lsp-server copy this folder, note where it came from,
and run every case. A change goes into msm first and is copied from here.

Each case is a `<name>.sql` script and a `<name>.json` with what a reader
finds in it:

```json
{
  "sections": [
    {"id": "140", "title": "Tables", "banner_line": 1, "body_start_line": 4, "body_end_line": 11}
  ],
  "error": "duplicate-section",
  "tokenizer": {"sections": []}
}
```

- `sections`: every banner, in the order of the script. Lines are 1-based
  and inclusive. Ids are strings, three digits as written.
  `banner_line` is the banner's first line (`-- ###`), `body_start_line` the
  line after its closing line, `body_end_line` the line before the next
  banner, or the script's last line. Text before the first banner (msm's
  pseudo-section `license`) is not listed.
- `error`, only where msm refuses the script: `duplicate-section` (an id
  appears twice; lsp-server reports it as a note of that kind) or
  `descending-section` (an id lower than one before it, in any script but
  a deployment script, whose first section is its kind, 003; not
  lsp-server's business). `sections` still lists what a
  reader finds.
- `tokenizer`, only where a reader that tokenizes the SQL (lsp-server) finds
  other sections than a line-based one (msm, the extension): a banner inside
  a string literal or a routine body is no banner to it. Where the two
  differ, msm refuses the script when a binary with the outline's
  `sections` is at hand.

`template_next.sql` is msm's `templates/scripts/schema_next.sql` rendered
with fixed values (`TEMPLATE_VALUES` in the test; one line each, so the
lines are the template's), since a raw template is no SQL; a test fails when
the template changes and the copy does not.
`lone_cr_ends_a_line.sql` has a title line ending in `\r\r\n` (a file
converted to CRLF twice): a lone `\r` is a line break, so an empty line
follows the title and the banner is no banner.
`template_next_crlf.sql` is its CRLF copy, kept byte-exact by
`.gitattributes`.
