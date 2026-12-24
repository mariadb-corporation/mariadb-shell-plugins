// The upstream functions the differential test runs. The operator module is
// not downloaded: build.py points it at a checkout with a replace directive
// (--operator or MARIADB_OPERATOR_DIR) in a copy of this file.
module differential

go 1.27.0

require github.com/mariadb-operator/mariadb-operator/v26 v26.0.0
