#!/bin/sh
# Per-team /tmp TTL buckets on this host. A team puts scratch in /tmp/<team>/ttl/<bucket>/ (it creates the folders
# itself, mkdir -p); an entry there is deleted once nothing inside it has changed for <bucket> (idle time, not age:
# an active run keeps it). Buckets: 15m 1h 4h 1d. Only those four folder names, exactly /tmp/*/ttl/<bucket>, are
# looked at (a linked team, ttl or bucket folder is skipped); nothing else is touched and no folder is created. Run from cron every 5 minutes.
# Optional first operand: the root to look under instead of /tmp (used by Baton's tests). See README.md beside it.
set -u
root="${1:-/tmp}"
for b in 15m:15 1h:60 4h:240 1d:1440; do
	name="${b%%:*}"; m="${b##*:}"
	for d in "$root"/*/ttl/"$name"; do
		# The bucket, its ttl/ and its team folder must all be real folders, never links.
		[ -d "$d" ] && [ ! -L "$d" ] && [ ! -L "${d%/*}" ] && [ ! -L "${d%/*/*}" ] || continue
		for e in "$d"/* "$d"/.[!.]* "$d"/..?*; do
			[ -e "$e" ] || [ -L "$e" ] || continue
			# Kept when anything inside changed within the bucket's time, or when find could not look at all of it.
			recent=$(find "$e" -mmin -"$m" -print -quit 2>/dev/null) || continue
			[ -n "$recent" ] && continue
			rm -rf -- "$e"
		done
	done
done
