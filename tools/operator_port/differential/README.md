# The operator port's differential test

`dba_plugin/dba_core/lib/cluster` translates pure functions of
mariadb-operator (`lib/cluster/operator/PORTMAP.json`). The differential
test runs each ported function and the Go function it comes from on the
same inputs - table edges and a few thousand random ones per function, from
a fixed seed - and fails where they answer differently, unless the
difference is one of the port's deliberate departures, listed with their
reasons in the `DEVIATIONS` table of
`dba_plugin/dba_core/tests/unit/test_cluster_differential.py`.

This folder is the Go side: `main.go` reads one vector per line on stdin,
`{"fn": <name>, "args": {...}}`, and writes the upstream answer per line,
`{"ok": ...}`, `{"err": ...}` or `{"panic": ...}`. The `overlay/*.go.txt`
files join the operator's packages at build time (`go build -overlay`) to
reach unexported functions; the checkout itself is never changed.
`build.py` copies the module, points its `go.mod` at the checkout with a
replace directive and builds it.

## Running it

Needs Go (on the PATH, `GO`, or `/usr/local/go/bin/go`) and a checkout of
mariadb-operator at the commit pinned in `lib/cluster/operator/UPSTREAM` (a
worktree will do):

```sh
cd dba_plugin/dba_core
MARIADB_OPERATOR_DIR=/path/to/mariadb-operator mariadb-shell --py -f run_tests.py --go -k differential
```

Without `MARIADB_OPERATOR_DIR` the checkout is `../mariadb-operator` next
to this repository. Without Go or the checkout the test is skipped; a
checkout at another commit fails it. The first build downloads the
operator's Go dependencies into the Go module cache.

To build the program alone: `tools/operator_port/differential/build.py
[--operator DIR] [--out FILE]`.

## After an upstream sync

Run it after `tools/operator_port/check.py`'s changes are ported and the
pin is moved. A function newly ported gets a case in `CASES` (and, if it
is unexported upstream, a wrapper in the overlay of its package); a new
difference is either a port bug, fixed "as the operator does", or a
deliberate departure, added to `DEVIATIONS` with its reason.
