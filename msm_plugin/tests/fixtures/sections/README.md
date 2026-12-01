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
  "ordered": true,
  "sections": [
    {"id": "140", "title": "Tables", "banner_line": 1, "body_start_line": 4, "body_end_line": 11}
  ],
  "error": "duplicate-section",
  "tokenizer": {"sections": []}
}
```

- `sections`: every banner, in the order of the script. Lines are 1-based.
  `banner_line` is the banner's first line (`-- ###`), `body_start_line` the
  line after its closing line, `body_end_line` the line before the next
  banner, or the script's last line. Text before the first banner (msm's
  pseudo-section `license`) is not listed.
- `ordered`: whether msm reads the script as one whose ids must ascend (a
  development script, version file or update script), or as a deployment
  script, which has its own order.
- `error`, only where msm refuses the script: `duplicate-section` (an id
  appears twice; lsp-server reports it as a note of that kind) or
  `descending-section` (an id lower than one before it, only when
  `ordered`; not lsp-server's business). `sections` still lists what a
  reader finds.
- `tokenizer`, only where a reader that tokenizes the SQL (lsp-server) finds
  other sections than a line-based one (msm, the extension): a banner inside
  a string literal or a routine body is no banner to it.

`template_next.sql` is msm's `templates/scripts/schema_next.sql` as is; a
test fails when the template changes and the copy does not.
`template_next_crlf.sql` is its CRLF copy, kept byte-exact by
`.gitattributes`.
