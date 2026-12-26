# Contributing

We welcome your code contributions. Learn all about how to get involved on the
https://mariadb.org/contribute/ web page.

Bugs for MariaDB Shell are filed using Jira at https://jira.mariadb.org/ for
the AIPL (AI Plugins) project https://jira.mariadb.org/projects/AIPL.

## Tests of a pull request

Every pull request to `main` needs the **Shell Plugins CI** status before it
can be merged: the plugins' test suites, run on the project's CI machine
against a MariaDB Server and a MariaDB Shell build, plus a lint step.

### Pull requests from a fork

The run GitHub starts for a pull request from a fork does not reach the CI
machine: code from outside the project runs there only after a maintainer has
read it. Until then the pull request shows *Tests need a maintainer* and waits
for the status. A maintainer runs the tests, and runs them again after each
new push, as the status belongs to the commit that was tested.

To test your change before you open the pull request, run the suite of each
plugin you changed, for example `cd msm_plugin && mariadb-shell --py -f
run_tests.py`.

### For maintainers: testing a pull request from a fork

1. Read every change of the pull request, up to its head commit. The run
   executes that code on the CI machine.
2. Run `tools/ci-pr.sh <pr number>`. It shows the head commit and the files
   it changes, asks, and starts the run for that commit only. The run refuses
   if the pull request has moved on by then.
3. The run tests the plugins the pull request changes and posts **Shell
   Plugins CI** on its head commit; the pull request shows it with its other
   checks.

Never start a run for commits you have not read. A pull request's title has no
say in it: `[bypass-ci]` is ignored in these runs.
