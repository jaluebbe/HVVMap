#!/bin/sh
# One operating day of the GTI archive (gti_live.sqlite) as its own SQLite
# file, packed with zstd: gti_live_YYYY-MM-DD.sqlite.zst in DEST. The archive
# itself keeps only GTI_ARCHIVE_KEEP_DAYS days. Needs sqlite3 and zstd.
#
# Usage: scripts/archive_day.sh DB DEST [YYYY-MM-DD]   (default: yesterday)
# Read back: zstd -d --long=27 FILE.sqlite.zst
set -eu

[ $# -ge 2 ] || { echo "usage: $0 DB DEST [YYYY-MM-DD]" >&2; exit 2; }
db=$1
dest=$2
day=${3:-$(TZ=Europe/Berlin date -d yesterday +%F)}
case $day in
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
    *) echo "bad day: $day" >&2; exit 2 ;;
esac

out=$dest/gti_live_$day.sqlite
if [ -e "$out.zst" ]; then
    echo "$out.zst: exists"
    exit 0
fi
mkdir -p "$dest"
tmp=$dest/.gti_live_$day.tmp
rm -f "$tmp" "$tmp.zst"
trap 'rm -f "$tmp" "$tmp.zst"' EXIT

start=$(date +%s)
sqlite3 -cmd ".timeout 60000" "$db" "VACUUM INTO '$tmp'"
sqlite3 "$tmp" "
    DELETE FROM departures WHERE operating_day <> '$day';
    DELETE FROM courses WHERE operating_day <> '$day';
    DELETE FROM queries WHERE substr(sent_at, 1, 10) <> '$day';
    VACUUM;"
rows=$(sqlite3 "$tmp" "SELECT count(*) FROM departures")
if [ "$rows" -eq 0 ]; then
    echo "$day: no departures in $db" >&2
    exit 1
fi
check=$(sqlite3 "$tmp" "PRAGMA integrity_check")
if [ "$check" != "ok" ]; then
    echo "$day: integrity check failed: $check" >&2
    exit 1
fi
size=$(du -h "$tmp" | cut -f1)
zstd -q -19 --long=27 -T0 "$tmp" -o "$tmp.zst"
zstd -q -t --long=27 "$tmp.zst"
mv "$tmp.zst" "$out.zst"
echo "$day: $rows departures, $size, packed $(du -h "$out.zst" | cut -f1)," \
    "$(($(date +%s) - start)) s"
