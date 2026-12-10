#!/bin/sh
set -eu
umask 077
mkdir -p "$1"
cd "$1"
mkfifo model ack
trap 'rm -f model ack; rmdir "$1"' EXIT
trap 'exit' TERM INT
exec 3<>model
echo ready
while IFS= read -r model <&3; do
  printf '%s\n' "$model"
done
