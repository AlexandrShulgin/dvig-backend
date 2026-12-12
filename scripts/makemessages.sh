#!/bin/sh
set -eu

locale=$1
shift
scan=$(mktemp -d)

cleanup() {
    rm -rf "$scan"
}
trap cleanup EXIT HUP INT TERM

for path in /app/*; do
    ln -s "$path" "$scan/$(basename "$path")"
done

mkdir "$scan/_dependencies"
unfold=$(python -c 'import pathlib, unfold; print(pathlib.Path(unfold.__file__).parent)')
ln -s "$unfold" "$scan/_dependencies/unfold"

cd "$scan"
python /app/manage.py makemessages --symlinks --locale "$locale" "$@"
