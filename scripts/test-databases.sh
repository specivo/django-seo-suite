#!/bin/sh
# Run the test suite on file-based SQLite, PostgreSQL, MySQL and MariaDB.
#
#   sh scripts/test-databases.sh [TARGET...] [-- COMMAND...]
#
# Targets (default: all of them, in this order):
#   sqlitefile  SQLite in a temporary file, journal mode DELETE
#   sqlitewal   SQLite in a temporary file, journal mode WAL
#   postgres    an existing server: set SEO_SUITE_TEST_POSTGRES_URL. Without it the
#               target is skipped, or fails when it was named on the command line.
#   mysql       a throwaway MySQL container (docker), removed afterwards
#   mariadb     a throwaway MariaDB container (docker), removed afterwards
#
# Without COMMAND each target runs the default and the sites variants:
#   $PYTHON -m pytest -q -p no:cacheprovider        (and again with SEO_SUITE_TEST_SITES=1)
# With COMMAND it runs once per target, with SEO_SUITE_TEST_DATABASE_URL and
# SEO_SUITE_TEST_DB (the target name) set, for example:
#   sh scripts/test-databases.sh mysql -- tox -e db-py312-dj61-mysql
#   sh scripts/test-databases.sh sqlitewal mysql -- .venv/bin/python -m pytest -m perf tests/perf -q
#
# Environment:
#   PYTHON                          interpreter with Django, pytest-django and the drivers
#                                   (default .venv/bin/python); mysql/mariadb need
#                                   mysqlclient, postgres needs psycopg
#   SEO_SUITE_TEST_POSTGRES_URL     postgres://user:pass@host:5432/dbname of a role allowed
#                                   to create the test database
#   SEO_SUITE_TEST_MYSQL_PORT       host port of the MySQL container (default 33306)
#   SEO_SUITE_TEST_MARIADB_PORT     host port of the MariaDB container (default 33307)
#   SEO_SUITE_TEST_MYSQL_IMAGE      default mysql:8.4
#   SEO_SUITE_TEST_MARIADB_IMAGE    default mariadb:10.11
#   SEO_SUITE_TEST_DB_MEMORY        memory limit of each container, tmpfs data included
#                                   (default 1g; 2g for the large performance data sets)
#
# Containers are named djseo-test-mysql and djseo-test-mariadb, listen on
# 127.0.0.1 only, keep their data in tmpfs, run without a binary log (it would
# fill the tmpfs during large purges) and are removed when the target
# finishes or the script is interrupted. One container runs at a time.
# The script is not meant for two parallel runs: the container names and
# ports are fixed (wrap it in the memory lock, which serialises runs).
# Exit status: 0 when every target passed or was skipped, 1 otherwise.

set -u

PYTHON=${PYTHON:-.venv/bin/python}
MYSQL_PORT=${SEO_SUITE_TEST_MYSQL_PORT:-33306}
MARIADB_PORT=${SEO_SUITE_TEST_MARIADB_PORT:-33307}
MYSQL_IMAGE=${SEO_SUITE_TEST_MYSQL_IMAGE:-mysql:8.4}
MARIADB_IMAGE=${SEO_SUITE_TEST_MARIADB_IMAGE:-mariadb:10.11}
DB_MEMORY=${SEO_SUITE_TEST_DB_MEMORY:-1g}
DB_PASSWORD=seo_suite
DB_NAME=seo_suite
ALL_TARGETS="sqlitefile sqlitewal postgres mysql mariadb"

targets=""
postgres_required=0
while [ $# -gt 0 ]; do
    case $1 in
        --) shift; break ;;
        all) targets="$targets $ALL_TARGETS" ;;
        postgres) targets="$targets $1"; postgres_required=1 ;;
        sqlitefile|sqlitewal|mysql|mariadb) targets="$targets $1" ;;
        -h|--help) sed -n '/^# Run the test suite/,/^# Exit status/p' "$0"; exit 0 ;;
        *) echo "unknown target: $1 (use: $ALL_TARGETS, all)" >&2; exit 2 ;;
    esac
    shift
done
[ -n "$targets" ] || targets=$ALL_TARGETS

workdir=$(mktemp -d "${TMPDIR:-/tmp}/seo-suite-db.XXXXXX") || exit 1
container=""
results=""
failed=0

cleanup() {
    if [ -n "$container" ]; then
        docker rm -f "$container" >/dev/null 2>&1
        container=""
    fi
    rm -rf "$workdir"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Run the suite (or the given command) once against $SEO_SUITE_TEST_DATABASE_URL.
run_suite() {
    if [ $# -gt 0 ]; then
        "$@"
        return
    fi
    suite_status=0
    echo "--- $SEO_SUITE_TEST_DB: default variant"
    "$PYTHON" -m pytest -q -p no:cacheprovider || suite_status=1
    echo "--- $SEO_SUITE_TEST_DB: sites variant"
    SEO_SUITE_TEST_SITES=1 "$PYTHON" -m pytest -q -p no:cacheprovider || suite_status=1
    return $suite_status
}

# start_container NAME IMAGE PORT ENV_PREFIX ADMIN: start it and wait until it accepts
# TCP connections. ADMIN is the image's admin client (mysqladmin, mariadb-admin); it
# pings over TCP from inside the container, so the entrypoint's temporary server
# (no networking) does not count and the host needs no driver.
start_container() {
    # Known before docker run returns, so an interrupt during a pull still removes it.
    container=$1
    docker rm -f "$1" >/dev/null 2>&1
    docker run -d --rm --name "$1" -p "127.0.0.1:$3:3306" \
        -e "$4_ROOT_PASSWORD=$DB_PASSWORD" -e "$4_DATABASE=$DB_NAME" \
        --tmpfs /var/lib/mysql:rw --memory "$DB_MEMORY" "$2" --skip-log-bin >/dev/null || return 1
    echo "--- waiting for $1 ($2) on 127.0.0.1:$3"
    tries=0
    until docker exec "$1" "$5" ping -h 127.0.0.1 -uroot "-p$DB_PASSWORD" --silent >/dev/null 2>&1; do
        tries=$((tries + 1))
        if [ $tries -ge 90 ]; then
            echo "$1 did not accept connections within 3 minutes" >&2
            docker logs --tail 20 "$1" >&2
            return 1
        fi
        sleep 2
    done
}

stop_container() {
    docker rm -f "$container" >/dev/null 2>&1
    container=""
}

# Prints the database URL of a target, or nothing when the target is skipped.
target_url() {
    case $1 in
        sqlitefile) echo "sqlite:///$workdir/seo_suite.sqlite3" ;;
        sqlitewal) echo "sqlite:///$workdir/seo_suite_wal.sqlite3?journal_mode=wal" ;;
        postgres) echo "${SEO_SUITE_TEST_POSTGRES_URL:-}" ;;
        mysql) echo "mysql://root:$DB_PASSWORD@127.0.0.1:$MYSQL_PORT/$DB_NAME" ;;
        mariadb) echo "mysql://root:$DB_PASSWORD@127.0.0.1:$MARIADB_PORT/$DB_NAME" ;;
    esac
}

run_target() {
    target=$1
    shift
    url=$(target_url "$target")
    if [ -z "$url" ]; then
        echo "--- $target: no server (set SEO_SUITE_TEST_POSTGRES_URL to a shared server)"
        if [ $postgres_required -eq 1 ]; then
            results="$results
$target FAILED (no SEO_SUITE_TEST_POSTGRES_URL)"
            failed=1
        else
            results="$results
$target skipped"
        fi
        return
    fi
    status=0
    case $target in
        mysql) start_container djseo-test-mysql "$MYSQL_IMAGE" "$MYSQL_PORT" MYSQL mysqladmin || status=1 ;;
        mariadb)
            start_container djseo-test-mariadb "$MARIADB_IMAGE" "$MARIADB_PORT" MARIADB mariadb-admin || status=1
            ;;
    esac
    if [ $status -eq 0 ]; then
        export SEO_SUITE_TEST_DATABASE_URL="$url" SEO_SUITE_TEST_DB="$target"
        run_suite "$@" || status=1
        unset SEO_SUITE_TEST_DATABASE_URL SEO_SUITE_TEST_DB
    fi
    [ -n "$container" ] && stop_container
    if [ $status -eq 0 ]; then
        results="$results
$target passed"
    else
        results="$results
$target FAILED"
        failed=1
    fi
}

# tox's database environments read these, so `-- tox -e db-...` uses the same ports.
export SEO_SUITE_TEST_MYSQL_URL="mysql://root:$DB_PASSWORD@127.0.0.1:$MYSQL_PORT/$DB_NAME"
export SEO_SUITE_TEST_MARIADB_URL="mysql://root:$DB_PASSWORD@127.0.0.1:$MARIADB_PORT/$DB_NAME"

for target in $targets; do
    run_target "$target" "$@"
done

echo
echo "=== database results"
echo "$results" | sed '/^$/d'
exit $failed
