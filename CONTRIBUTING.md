# Contributing

We welcome your code contributions. Learn all about how to get involved on the
https://mariadb.org/contribute/ web page.

Bugs for MariaDB Shell are filed using Jira at https://jira.mariadb.org/ for
the AIPL (AI Plugins) project https://jira.mariadb.org/projects/AIPL.

## Documentation

The docstrings of the plugins become MariaDB Shell's API Reference and the
descriptions of the MCP tools, so they follow the MariaDB documentation style
guide, as the Markdown files do: American English (color, behavior, canceled,
labeled), without typos. A name the code defines, such as a dictionary key or
a status value, keeps its spelling inside a code span (`` `...` `` or
``` ``...`` ```).

`scripts/check_spelling.py` checks the docstrings and the Markdown files with
codespell (`pip install codespell`). CI runs it on every pull request, and the
required check fails when it finds a word.
