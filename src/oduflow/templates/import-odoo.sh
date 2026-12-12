#!/usr/bin/env bash
#
# Oduflow — import an Odoo.sh database into an Oduflow template.
#
# Run this INSIDE an Odoo.sh shell (production build). It finds the platform's
# latest daily backup (dump + filestore), then streams it to your Oduflow
# server, which restores it as a template. Nothing large is written to disk:
# the filestore is tarred on the fly and streamed straight to the upload.
#
# The upload is resumable: on a re-run it asks the server what it already has
# and only sends the missing pieces (manifest, dump, individual filestore
# hash-directories, or addon repositories).
#
#   curl -sSfL https://YOUR-SERVER/import-odoo.sh | bash -s -- \
#        --server https://YOUR-SERVER --token <TOKEN>
#
# Optional flags (usually set for you by the dashboard checkboxes) also bring
# over the addons Odoo.sh ran with, beyond the standard modules in the image:
#   --with-enterprise    download Odoo Enterprise into a local extra-addons repo
#   --with-themes        download Odoo Themes into a local extra-addons repo
#   --with-extra-addons  add the extra repos (OCA etc.): reachable ones are
#                        cloned from their origin when on a named branch;
#                        other checkouts are downloaded as local repos
#
# Database only (the "Database only" checkbox) skips the filestore entirely —
# for a dev template the database and addons are usually enough:
#   --without-filestore  upload the manifest and SQL dump but no filestore
#
# The --token is minted by the "Import from Odoo.sh" button in the Oduflow
# dashboard. It expires after 15 minutes without a request, so start the import
# within 15 minutes; it then stays valid while the upload keeps sending data, up
# to 24 hours after it was generated. If it expires, generate a new command for
# the same template with the same options (Enterprise, Themes, Extra addons,
# Database only and "Continue if some addons are unavailable"): the import
# resumes from the parts already uploaded.
set -euo pipefail

SERVER=""
TOKEN=""
WITH_ENTERPRISE=0
WITH_THEMES=0
WITH_EXTRA=0
WITHOUT_FILESTORE=0
while [ $# -gt 0 ]; do
    case "$1" in
        --server) SERVER="${2:-}"; shift 2 ;;
        --server=*) SERVER="${1#*=}"; shift ;;
        --token) TOKEN="${2:-}"; shift 2 ;;
        --token=*) TOKEN="${1#*=}"; shift ;;
        --with-enterprise) WITH_ENTERPRISE=1; shift ;;
        --with-themes) WITH_THEMES=1; shift ;;
        --with-extra-addons) WITH_EXTRA=1; shift ;;
        --without-filestore) WITHOUT_FILESTORE=1; shift ;;
        -h|--help)
            # The header comment, up to the first line of code.
            awk 'NR > 1 && !/^#/ { exit } NR > 1 { sub(/^# ?/, ""); print }' "$0"
            exit 0 ;;
        *) echo "ERROR: unknown argument: $1" >&2; exit 2 ;;
    esac
done

[ -n "$SERVER" ] || { echo "ERROR: --server is required" >&2; exit 2; }
[ -n "$TOKEN" ]  || { echo "ERROR: --token is required" >&2; exit 2; }
SERVER="${SERVER%/}"

# Resolve redirects up front (e.g. http -> https) so every upload hits the
# final URL directly — POSTs must not rely on redirect-following, which would
# drop the request body.
EFFECTIVE="$(curl -fsSIL -o /dev/null -w '%{url_effective}' "${SERVER}/import-odoo.sh" 2>/dev/null || true)"
if [ -n "$EFFECTIVE" ] && [ "${EFFECTIVE%/import-odoo.sh}" != "$EFFECTIVE" ]; then
    SERVER="${EFFECTIVE%/import-odoo.sh}"
fi

DB="${PGDATABASE:-}"
[ -n "$DB" ] || {
    echo "ERROR: PGDATABASE is not set — run this inside the Odoo.sh shell." >&2
    exit 2
}

BK="$HOME/backup.daily/${DB}_daily"
SQL_GZ="${BK}.sql.gz"
MANIFEST="${BK}.json"
FS="${BK}/home/odoo/data/filestore/${DB}"

if [ ! -f "$SQL_GZ" ] || [ ! -f "$MANIFEST" ]; then
    echo "ERROR: daily backup not found for database '$DB'." >&2
    echo "       Expected:" >&2
    echo "         $SQL_GZ" >&2
    echo "         $MANIFEST" >&2
    echo "       Daily backups are kept on production builds. If it is missing," >&2
    echo "       trigger a backup from the Odoo.sh dashboard and try again." >&2
    exit 3
fi
if [ "$WITHOUT_FILESTORE" != 1 ] && [ ! -d "$FS" ]; then
    echo "ERROR: filestore directory not found: $FS" >&2
    echo "       To import the database without the filestore, re-run the" >&2
    echo "       same command with --without-filestore." >&2
    exit 3
fi

AUTH="Authorization: Bearer ${TOKEN}"
API="${SERVER}/api/templates/import"

# Large single payloads (SQL dump, addon tarballs) are uploaded in parts so
# they survive proxies that cap request body size — Cloudflare, for one, rejects
# bodies over 100 MB with a 413. 90 MiB per part stays safely under that.
PART_BYTES=$((90 * 1024 * 1024))

STATUS_FILE="$(mktemp)"
RESULT_FILE="$(mktemp)"
RESP_FILE="$(mktemp)"
MANIFEST_COPY="$(mktemp)"
ADDON_TAR=""  # an addon tar being uploaded; a rejected token exits mid-upload
trap 'rm -f "$STATUS_FILE" "$RESULT_FILE" "$RESP_FILE" "$MANIFEST_COPY" ${ADDON_TAR:+"$ADDON_TAR"}' EXIT
TEMPLATE_NAME=""  # from the status reply, for the "token expired" hint

# ---- helpers ---------------------------------------------------------------

human() {  # bytes -> human readable
    awk -v b="${1:-0}" 'BEGIN{
        split("B KB MB GB TB", u, " "); i=1;
        while (b>=1024 && i<5){ b/=1024; i++ }
        if (i==1) printf "%d%s", b, u[i]; else printf "%.1f%s", b, u[i]
    }'
}

json_field() {  # file expr  (expr is python on obj `d`)
    python3 -c 'import sys,json
d=json.load(open(sys.argv[1]))
print('"$2"')' "$1" 2>/dev/null || true
}

backup_identity() {
    # Detect a replacement of the dump or filestore tree even while the
    # platform is still updating the manifest.
    python3 -c 'import os, sys
for path in sys.argv[1:]:
    st = os.stat(path)
    print(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)' \
        "$SQL_GZ" "$MANIFEST" ${FS_FOR_CHECK:+"$FS_FOR_CHECK"}
}

FS_FOR_CHECK=""
if [ "$WITHOUT_FILESTORE" != 1 ]; then FS_FOR_CHECK="$FS"; fi
initial_backup="$(backup_identity)"
cp "$MANIFEST" "$MANIFEST_COPY"

urlencode() {  # one query-string component
    python3 -c 'import sys, urllib.parse
print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"
}

addon_remote_json() {  # name origin branch
    python3 -c 'import json, sys
print(json.dumps({"name": sys.argv[1], "origin_url": sys.argv[2], "branch": sys.argv[3]}))' \
        "$1" "$2" "$3"
}

api() {  # curl args... -> prints "<http status> <curl exit>", body in $RESP_FILE
    # Every request to the ingest API goes through here. curl runs without -f
    # so the status and the server's JSON error both survive on any curl
    # version; "000" means no response arrived. curl's exit code is reported
    # too: a 2xx with a non-zero exit (e.g. 18, the reply was cut off) is not a
    # confirmed success. Never fails itself, so a data source piped into it
    # (dd, tar) decides the pipeline's status under pipefail.
    local code rc=0
    : > "$RESP_FILE"
    code="$(curl -sS -o "$RESP_FILE" -w '%{http_code}' -H "$AUTH" "$@")" || rc=$?
    printf '%s %s' "${code:-000}" "$rc"
}

reply_kind() {  # optional range end and total for byte acknowledgements
    python3 -c 'import json, sys
try:
    d = json.loads(open(sys.argv[1], "rb").read().decode("utf-8", "replace"))
except ValueError:
    d = None
if not isinstance(d, dict) or not isinstance(d.get("ok"), bool):
    print("foreign")
elif d["ok"] and len(sys.argv) > 2:
    received = d.get("received")
    end, total = map(int, sys.argv[2:])
    valid = (type(received) is int and end <= received <= total
             and d.get("complete") is (received == total))
    print("ok" if valid else "range")
else:
    print("ok" if d["ok"] else "error")' "$RESP_FILE" "$@" 2>/dev/null || echo foreign
}

server_error() {  # the "error" of the last reply, else the start of its body
    python3 -c 'import json, sys
raw = open(sys.argv[1], "rb").read().decode("utf-8", "replace")
try:
    msg = json.loads(raw).get("error") or raw
except (ValueError, AttributeError):
    msg = raw
print(" ".join(str(msg).split())[:300] or "(empty body)")' "$RESP_FILE" 2>/dev/null || true
}

same_options() {  # indent -> which import options a new command must repeat
    # A new command from the dashboard starts with every option cleared, and the
    # token decides the filestore mode and the addon error policy. Resuming with
    # other options can skip an addon that was not uploaded yet, or change what
    # finalize publishes.
    local pad="$1" on="" off="" opt flag
    for opt in "Enterprise addons:$WITH_ENTERPRISE" "Themes:$WITH_THEMES" \
               "Extra addons:$WITH_EXTRA" "Database only:$WITHOUT_FILESTORE"; do
        flag="${opt##*:}"; opt="${opt%:*}"
        if [ "$flag" = 1 ]; then on="${on:+$on, }$opt"; else off="${off:+$off, }$opt"; fi
    done
    echo "${pad}with the same options as this run:" >&2
    [ -z "$on" ] || echo "${pad}  ticked:   $on" >&2
    [ -z "$off" ] || echo "${pad}  unticked: $off" >&2
    echo "${pad}and the same \"Continue if some addons are unavailable\" choice." >&2
}

template_ref() {  # "template 'name'", or a description before the name is known
    if [ -n "$TEMPLATE_NAME" ]; then
        printf "template '%s'" "$TEMPLATE_NAME"
    else
        printf 'template you were importing into'
    fi
}

token_expired() {
    # The token timed out. Retrying with it cannot work, but everything already
    # uploaded stays staged on the server, so a new token for the same template
    # continues from there.
    echo >&2
    echo "ERROR: the server no longer accepts this import token:" >&2
    echo "       $(server_error)" >&2
    echo "       A token expires after 15 minutes without a request, and in any" >&2
    echo "       case 24 hours after it was generated." >&2
    echo "       What was uploaded so far is kept. To continue the import:" >&2
    echo "         1. In the Oduflow dashboard, click \"Import from Odoo.sh\" and" >&2
    echo "            generate a new command for the same template${TEMPLATE_NAME:+ ('$TEMPLATE_NAME')}" >&2
    same_options "            "
    echo "         2. Run that new command here. It skips what is already uploaded." >&2
    exit 4
}

backup_hint() {
    local stamp
    stamp="$(json_field "$MANIFEST_COPY" 'd.get("backup_datetime_utc") or ""')"
    echo "       The template name alone cannot confirm an overwrite." >&2
    if [ -n "$stamp" ]; then
        echo "       Compare Backup (UTC) in template details with $stamp." >&2
    else
        echo "       This backup has no timestamp. Check the server import log." >&2
    fi
    echo "       If the backup was already present or the result is unclear," >&2
    echo "       check the server log before retrying." >&2
}

token_unknown() {
    # The server has no such token. A successful finalize uses its token up,
    # so this is also what re-running a command whose finalize reply was lost
    # looks like — the template may already be published, with nothing staged.
    echo >&2
    echo "ERROR: the server does not know this import token:" >&2
    echo "       $(server_error)" >&2
    echo "       A completed import uses its token up, so the import may already" >&2
    echo "       be finished (for example, if the reply to an earlier run was lost)." >&2
    echo "         1. First open the Templates tab in the Oduflow dashboard and look" >&2
    echo "            for the $(template_ref)." >&2
    backup_hint
    echo "         2. Only if the import failed, click \"Import from Odoo.sh\" and" >&2
    echo "            generate a new command for the same template" >&2
    same_options "            "
    echo "            Run that new command here." >&2
    exit 4
}

auth_rejected() {  # a 401: from Oduflow (the token), or from something in front of it
    if [ "$(reply_kind)" = error ]; then
        case "$(server_error)" in
            *[Ee]xpired*) token_expired ;;
            *) token_unknown ;;
        esac
    fi
    echo >&2
    echo "ERROR: HTTP 401 that did not come from Oduflow:" >&2
    echo "       $(server_error)" >&2
    echo "       A proxy or gateway between this shell and Oduflow refused the" >&2
    echo "       request. The import token is not the cause, so a new one will not" >&2
    echo "       help. Make sure ${API}/ is reachable" >&2
    echo "       without extra authentication, then re-run the same command." >&2
    exit 4
}

reply_ok() {  # "<status> <curl exit>" source_exit what -> 0 only on a confirmed 2xx
    # A rejected token (or a 401 from a proxy) stops the import. Anything else
    # that is not a confirmed success is explained and left to the caller to
    # retry: the uploads are idempotent (the server skips parts it already
    # has), so resending after an unconfirmed 2xx is safe.
    local code="${1% *}" rc="${1#* }" src="${2:-0}" what="$3"
    shift 3
    [ "$code" != 401 ] || auth_rejected
    if [[ "$code" == 2?? ]] && [ "$rc" = 0 ] && [ "$src" = 0 ]; then
        case "$(reply_kind "$@")" in
            ok) return 0 ;;
            range) echo "   $what: unexpected number of bytes acknowledged" >&2 ;;
            error) echo "   $what: $(server_error)" >&2 ;;
            *) echo "   $what: HTTP $code without an Oduflow acknowledgement" >&2 ;;
        esac
        return 1
    fi
    if [ "$src" != 0 ]; then
        echo "   $what: reading the local data failed (exit $src)" >&2
    elif [[ "$code" == 2?? ]]; then
        echo "   $what: HTTP $code, but the reply did not arrive intact (curl exit $rc)" >&2
    elif [ "$code" = 000 ]; then
        echo "   $what: no response from the server (curl exit $rc)" >&2
    else
        echo "   $what: HTTP $code: $(server_error)" >&2
    fi
    return 1
}

retry_hint() {
    echo "       Re-run the same command to resume. If the token has expired by then" >&2
    echo "       (15 minutes without a request), generate a new command for the same" >&2
    echo "       template in the dashboard instead; it resumes from the same point." >&2
    same_options "       "
}

send() {  # what curl-args... -> 0 once a small idempotent request is confirmed
    local what="$1" tries=0 res
    shift
    while :; do
        res="$(api "$@")"
        reply_ok "$res" 0 "$what" && return 0
        tries=$((tries + 1))
        [ "$tries" -ge 3 ] && return 1
        sleep 2
    done
}

upload_ranges() {  # file url extra_query start_offset [label]
    # POST a local file to `url` in <=PART_BYTES parts, one request each, so no
    # single request exceeds a proxy's body limit. Each part carries
    # offset=<byte>&total=<size>; the server appends in order and assembles the
    # file once the last part lands. Resumable: pass the server's current byte
    # count as start_offset. dd reads byte ranges directly (no temp splits).
    local file="$1" url="$2" extra="$3" off="${4:-0}" label="${5:-upload}"
    local total len q
    total="$(wc -c < "$file")"
    total="${total//[[:space:]]/}"  # some wc versions pad the count
    [ "$off" -lt 0 ] && off=0
    [ "$off" -ge "$total" ] && off=0   # unassembled or invalid resume point
    while [ "$off" -lt "$total" ]; do
        len=$PART_BYTES
        [ $((off + len)) -gt "$total" ] && len=$((total - off))
        q="offset=${off}&total=${total}"
        [ -n "$extra" ] && q="${extra}&${q}"
        local tries=0 res src
        while :; do
            # A part the server already has is answered 2xx and discarded, so
            # an unconfirmed part is simply sent again.
            src=0
            res="$(dd if="$file" bs=1048576 iflag=skip_bytes,count_bytes \
                       skip="$off" count="$len" 2>/dev/null \
                   | api -H "Content-Type: application/octet-stream" \
                         -T - -X POST "${url}?${q}")" || src=$?
            reply_ok "$res" "$src" "$label part at byte $off" "$((off + len))" "$total" && break
            tries=$((tries + 1))
            [ "$tries" -ge 3 ] && return 1
            sleep 2
        done
        off=$((off + len))
        local pct=0
        [ "$total" -gt 0 ] && pct=$(( off * 100 / total ))
        printf '\r>> %s [%3d%%] %s / %s\033[K' \
            "$label" "$pct" "$(human "$off")" "$(human "$total")" >&2
    done
    echo >&2
    return 0
}

# ---- status (drives resume) ------------------------------------------------

echo ">> Importing '$DB' into Oduflow at $SERVER"

status_tries=0
while :; do
    res="$(api "${API}/status")"
    code="${res% *}"; rc="${res#* }"
    [ "$code" != 401 ] || auth_rejected
    # A 2xx whose body was cut off is asked again, never trusted.
    [[ "$code" == 2?? && "$rc" != 0 ]] || break
    status_tries=$((status_tries + 1))
    if [ "$status_tries" -ge 3 ]; then
        echo "ERROR: the status reply from $SERVER did not arrive intact" >&2
        echo "       (HTTP $code, curl exit $rc). Check the network, then re-run" >&2
        echo "       the same command." >&2
        exit 4
    fi
    echo "   status: HTTP $code, but the reply did not arrive intact (curl exit $rc); retrying" >&2
    sleep 2
done
cp "$RESP_FILE" "$STATUS_FILE"
if [ "$code" = 000 ]; then
    echo "ERROR: could not reach $SERVER." >&2
    echo "       Check the --server URL and the network, then retry." >&2
    exit 4
fi
# Oduflow answered but refused, e.g. 409 while it recovers an interrupted
# publication of this template: show its reason, not the URL advice below.
if [[ "$code" != 2?? ]] && [ "$(reply_kind)" = error ]; then
    echo "ERROR: the server refused the status request (HTTP $code):" >&2
    echo "       $(server_error)" >&2
    echo "       Re-run the same command once that is resolved." >&2
    exit 4
fi

# Hard gate: the status body must be Oduflow's JSON with ok=true. Anything
# else (a proxy page, a redirect body, an HTML error) means the uploads
# would go nowhere — abort NOW instead of "uploading" gigabytes into a 3xx.
if [[ "$code" != 2?? ]] || [ "$(reply_kind)" != ok ]; then
    echo "ERROR: unexpected response from ${API}/status:" >&2
    head -c 300 "$STATUS_FILE" >&2; echo >&2
    echo "       Check that --server points at your Oduflow dashboard URL" >&2
    echo "       (https, no proxy pages in between), then retry." >&2
    exit 4
fi

TEMPLATE_NAME="$(json_field "$STATUS_FILE" 'd.get("template_name") or ""')"
staged_backup="$(json_field "$STATUS_FILE" 'd.get("progress",{}).get("backup_datetime_utc") or ""')"
local_backup="$(json_field "$MANIFEST_COPY" 'd.get("backup_datetime_utc") or ""')"
if [[ -n "$staged_backup" && "$staged_backup" != "$local_backup" ]]; then
    echo "ERROR: the staged backup ($staged_backup) differs from this backup ($local_backup)." >&2
    echo "       Resume with the original backup or use another template." >&2
    exit 4
fi
have_manifest="$(json_field "$STATUS_FILE" 'd.get("progress",{}).get("manifest") and 1 or ""')"
have_dump="$(json_field "$STATUS_FILE" 'd.get("progress",{}).get("dump") and 1 or ""')"
have_dump_bytes="$(json_field "$STATUS_FILE" 'str(d.get("progress",{}).get("dump_bytes",0))')"
[ -n "$have_dump_bytes" ] || have_dump_bytes=0
done_chunks=" $(json_field "$STATUS_FILE" '" ".join(d.get("progress",{}).get("filestore_chunks",[]))') "
done_addons=" $(json_field "$STATUS_FILE" '" ".join(d.get("progress",{}).get("addons",[]))') "
done_remote=" $(json_field "$STATUS_FILE" '" ".join(d.get("progress",{}).get("remote_addons",[]))') "

ambiguous_addon_staging() {
    echo "ERROR: cannot identify the staged addon '$1' safely." >&2
    echo "       Start a new import from the dashboard with a different template name." >&2
    exit 5
}

# Older clients could stage an extra under a name reserved for a standard
# checkout. That entry would also affect finalization when no addons are requested.
standard_addons=" $(json_field "$STATUS_FILE" '" ".join(n for n, category in d.get("progress",{}).get("addon_categories",{}).items() if n == category)') "
for category in enterprise themes; do
    if [[ "$done_remote" == *" $category "* ]] ||
       [[ "$done_addons" == *" $category "* && "$standard_addons" != *" $category "* ]]; then
        ambiguous_addon_staging "$category"
    fi
done

# ---- manifest --------------------------------------------------------------

if [ -z "$have_manifest" ]; then
    echo ">> uploading manifest"
    if ! send "manifest" -H "Content-Type: application/json" \
              --data-binary @"$MANIFEST_COPY" -X POST "${API}/manifest"; then
        echo "ERROR: failed to upload the manifest." >&2
        retry_hint
        exit 5
    fi
else
    echo ">> manifest already uploaded, skipping"
fi

# ---- dump ------------------------------------------------------------------

if [ -z "$have_dump" ]; then
    dump_total="$(wc -c < "$SQL_GZ")"
    echo ">> uploading SQL dump ($(human "$dump_total"), resuming from $(human "$have_dump_bytes"))"
    # Chunked so no single request exceeds a proxy body limit (e.g. Cloudflare's
    # 100 MB); resumes from what the server already has.
    if ! upload_ranges "$SQL_GZ" "${API}/dump" "" "$have_dump_bytes" "dump"; then
        echo "ERROR: failed to upload SQL dump after retries." >&2
        retry_hint
        exit 5
    fi
else
    echo ">> SQL dump already uploaded, skipping"
fi

# ---- filestore (chunked by top-level hash directory) -----------------------

dir_bytes() {  # exact on GNU coreutils (du -sb); KB-approx fallback elsewhere
    local b
    if b="$(du -sb "$1" 2>/dev/null | cut -f1)"; then
        printf '%s' "$b"
    else
        b="$(du -sk "$1" | cut -f1)"
        printf '%s' "$((b * 1024))"
    fi
}

progress() {  # done total label
    local pct=0
    [ "$2" -gt 0 ] && pct=$(( $1 * 100 / $2 ))
    printf '\r>> filestore [%3d%%] %s / %s  %-14s\033[K' \
        "$pct" "$(human "$1")" "$(human "$2")" "$3" >&2
}

upload_chunk() {  # name
    local c="$1" tries=0 res src
    while :; do
        # -T - streams the tar as it is produced (chunked transfer encoding);
        # --data-binary @- would buffer the whole chunk in RAM first.
        # tar can emit a complete archive while reporting skipped files.
        # The server stages this stream only if tar exited successfully and
        # we appended its completion marker. Failed attempts stay resumable.
        src=0
        res="$( { tar -C "$FS" -cf - "$c" && printf 'ODUFLOW-TAR-OK\n'; } \
               | api -H "Content-Type: application/x-tar" \
                     -T - -X POST "${API}/filestore?chunk=${c}&trailer=1")" || src=$?
        reply_ok "$res" "$src" "filestore chunk '$c'" && return 0
        tries=$((tries + 1))
        [ "$tries" -ge 3 ] && return 1
        sleep 2
    done
}

upload_filestore() {
    local path name c
    local -a chunks=() remaining=()
    local total_bytes=0 done_bytes=0
    for path in "$FS"/*; do
        [ -d "$path" ] || continue
        name="$(basename "$path")"
        if [[ "$name" =~ ^[0-9a-f]{2}$ ]] || [ "$name" = "checklist" ]; then
            chunks+=("$name")
            total_bytes=$((total_bytes + $(dir_bytes "$path")))
        fi
    done

    EXPECTED_CHUNKS="$(IFS=,; echo "${chunks[*]}")"
    for c in "${chunks[@]}"; do
        if [[ "$done_chunks" == *" $c "* ]]; then
            done_bytes=$((done_bytes + $(dir_bytes "$FS/$c")))
        else
            remaining+=("$c")
        fi
    done

    echo ">> filestore: $(human "$total_bytes") in ${#chunks[@]} chunks (${#remaining[@]} to upload)"
    for c in "${remaining[@]}"; do
        progress "$done_bytes" "$total_bytes" "uploading $c"
        if ! upload_chunk "$c"; then
            echo >&2
            echo "ERROR: failed to upload filestore chunk '$c' after retries." >&2
            retry_hint
            exit 5
        fi
        done_bytes=$((done_bytes + $(dir_bytes "$FS/$c")))
        progress "$done_bytes" "$total_bytes" "done $c"
    done
    progress "$total_bytes" "$total_bytes" "complete"
    echo >&2
}

if [ "$WITHOUT_FILESTORE" = 1 ]; then
    # The server also learns this at finalize, so chunks staged by an earlier,
    # interrupted full run are not promoted as a partial filestore.
    echo ">> filestore: skipped (--without-filestore)"
else
    upload_filestore
fi

# ---- addons (optional: enterprise / themes / extra repos) ------------------
#
# The daily backup holds only the database and filestore; the addons Odoo.sh
# runs with live on the build filesystem. When asked (--with-*), inspect the
# running server's --addons-path, classify each entry, and bring over what the
# image doesn't already ship. HTTPS extras on named branches are announced by
# their origin (Oduflow clones them, keeping them updatable); everything else is
# tarred and streamed as a local (remote-less) extra-addons repo.

detect_addons_path() {
    # Prefer the live odoo-bin command line (source of truth), fall back to the
    # generated odoo.conf. Only the "--addons-path=..." (=-joined) form is used
    # by Odoo.sh.
    local ap
    # -e is essential: without it ps only lists processes sharing the caller's
    # controlling terminal, and the odoo-bin daemon (started outside the SSH
    # tty) would never be seen — detection would always fall through to
    # odoo.conf. Verified empirically on an Odoo.sh shell.
    ap="$(ps -eww -o args= 2>/dev/null | tr ' ' '\n' \
          | grep -m1 -E '^--addons-path=' | sed 's/^--addons-path=//')" || true
    if [ -n "$ap" ]; then printf '%s' "$ap"; return 0; fi
    local conf="$HOME/.config/odoo/odoo.conf"
    if [ -f "$conf" ]; then
        ap="$(grep -E '^[[:space:]]*addons_path[[:space:]]*=' "$conf" \
              | head -n1 | sed -E 's/^[^=]*=[[:space:]]*//')" || true
        if [ -n "$ap" ]; then printf '%s' "$ap"; return 0; fi
    fi
    return 1
}

addon_branch() {  # path -> named branch, or empty for a detached checkout
    git -C "$1" symbolic-ref --quiet --short HEAD 2>/dev/null || true
}

sanitize_addon_name() {  # path -> [a-z0-9_-] name (<=63)
    local raw="$1" rel
    case "$raw" in
        "$ADDON_SRC"/user/*) rel="${raw#"$ADDON_SRC"/user/}" ;;
        *) rel="$(basename "$raw")" ;;
    esac
    rel="$(printf '%s' "$rel" | tr '[:upper:]/' '[:lower:]-' | tr -cd 'a-z0-9_-')"
    printf '%s' "${rel:0:63}"
}

archive_addon_files() {  # checkout path, output tar
    # Keep the working copy (including local edits) and leave ignored,
    # untracked files such as credentials out of the upload altogether.
    python3 - "$1" "$2" <<'PY'
import io, os, subprocess, sys, tarfile, tempfile

root = os.path.realpath(sys.argv[1])
base = os.path.basename(root)
marker = ".oduflow-tracked-ignored"
if os.path.lexists(os.path.join(root, marker)):
    sys.exit("Reserved import filename already exists: " + marker)

tracked = bytearray()

def add_checkout(archive, directory, git, prefix=""):
    def files(*flags):
        names = subprocess.check_output(git + ["ls-files", "-z", "--exclude-standard", *flags])
        return {os.fsdecode(name).rstrip("/") for name in names.split(b"\0") if name}

    include = files("--cached", "--others")
    # A submodule becomes an ordinary directory in the seeded repository.
    # Parent ignore rules can then match any of its previously tracked files.
    restore = files("--cached") if prefix else files("--cached", "--ignored")
    for name in sorted(include):
        path = os.path.join(directory, name)
        if ".git" in name.split("/") or os.path.realpath(path) != path:
            continue
        relative = prefix + name
        if os.path.isdir(path):
            # Git lists an initialized submodule as one directory entry.
            # Let its own index and excludes select its working copy files.
            metadata = os.path.join(path, ".git")
            if os.path.lexists(metadata) and not os.path.islink(metadata):
                add_checkout(archive, path, ["git", "-C", path], relative + "/")
        elif os.path.isfile(path):
            archive.add(path, arcname=base + "/" + relative, recursive=False)
            if name in restore:
                tracked.extend(os.fsencode(relative) + b"\0")

git = ["git", "-C", root]
with tempfile.TemporaryDirectory() as empty, tarfile.open(sys.argv[2], "w") as archive:
    probe = subprocess.run(git + ["rev-parse", "--show-toplevel"], capture_output=True,
                           env=dict(os.environ, LC_ALL="C"))
    if probe.returncode:
        # A Git error (e.g. unreadable config) must not silently bypass
        # checkout-specific excludes or lose the original index.
        if os.path.lexists(os.path.join(root, ".git")) or b"not a git repository" not in probe.stderr:
            sys.exit("Could not inspect addon checkout: " + root)
        # A plain directory has no tracked files, but still honor .gitignore.
        subprocess.run(["git", "init", "-q", "--bare", empty], check=True)
        git += ["--git-dir=" + empty, "--work-tree=" + root]
    archive.add(root, arcname=base, recursive=False)
    add_checkout(archive, root, git)
    if tracked:
        info = tarfile.TarInfo(base + "/" + marker)
        info.size = len(tracked)
        archive.addfile(info, io.BytesIO(tracked))
PY
}

upload_addon_files() {  # path name branch category
    # Addon tars can exceed a proxy body limit (Enterprise is hundreds of MB),
    # so buffer the tar to a file and upload it in parts. The temp lives next to
    # the backups ($HOME), which has room; the filestore is streamed elsewhere.
    local path="$1" name="$2" branch="$3" cat="$4"
    local tmptar rc
    tmptar="$(mktemp "$HOME/.oduflow-addon-XXXXXX.tar")"
    ADDON_TAR="$tmptar"
    if ! archive_addon_files "$path" "$tmptar"; then
        rm -f "$tmptar"; ADDON_TAR=""; return 1
    fi
    upload_ranges "$tmptar" "${API}/addon" \
        "name=$(urlencode "$name")&branch=$(urlencode "$branch")&category=$(urlencode "$cat")" \
        0 "addon ${name}"
    rc=$?
    rm -f "$tmptar"; ADDON_TAR=""
    return "$rc"
}

announce_addon_remote() {  # name origin branch
    send "extra '$1'" -H "Content-Type: application/json" \
        --data-binary "$(addon_remote_json "$1" "$2" "$3")" \
        -X POST "${API}/addon-remote"
}

MISSING_ADDONS=()    # requested addons that could not be found
ADDON_DISCOVERY_WARNINGS=()
declare -A EXTRA_PATHS=()
ADDON_SRC="$HOME/src"

collect_addon_dir() {  # one addons directory (never split on commas)
    local p="${1%/}"
    [ -n "$p" ] && [ -d "$p" ] || return 0
    p="$(cd -- "$p" && pwd -P)" || return 0
    if [[ "$p" -ef "$ADDON_SRC/odoo/addons" || "$p" -ef "$ADDON_SRC/odoo/odoo/addons" ]]; then
        return 0  # shipped in the Odoo image
    fi
    # Odoo may list the addons/ subdirectory of a checkout. Stage the root,
    # so a checkout found through either discovery path gets the same name.
    case "$p" in
        */addons)
            if [ -e "${p%/addons}/.git" ] && [ ! -e "$p/.git" ]; then
                p="${p%/addons}"
            fi ;;
    esac
    if [[ "$p" -ef "$ADDON_SRC/user" || "$p" -ef "$ADDON_SRC/enterprise" ||
          "$p" -ef "$ADDON_SRC/themes" || "$p" -ef "$ADDON_SRC/enterprise/addons" ||
          "$p" -ef "$ADDON_SRC/themes/addons" ]]; then
        return 0
    fi
    [ "$WITH_EXTRA" = 0 ] || EXTRA_PATHS["$p"]=1
}

import_extra_checkout() {  # checkout root, unique addon name
    local path="$1" name="$2" origin branch
    origin="$(git -C "$path" remote get-url origin 2>/dev/null || true)"
    branch="$(addon_branch "$path")"
    if [[ "$origin" == https://* && -n "$branch" ]]; then
        if [[ "$done_remote" == *" $name "* ]]; then
            echo ">> extra '$name': already announced, skipping"
            return 0
        fi
        echo ">> extra '$name': from remote $origin @ $branch"
        announce_addon_remote "$name" "$origin" "$branch" \
            || { echo "ERROR: failed to announce extra repo '$name'." >&2; exit 5; }
    else
        # A detached submodule's files reflect the superproject's pinned commit.
        # A previously announced remote alone can be replaced by this archive.
        if [[ "$done_addons" == *" $name "* ]]; then
            [[ "$done_remote" != *" $name "* ]] || ambiguous_addon_staging "$name"
            echo ">> extra '$name': already uploaded, skipping"
            return 0
        fi
        echo ">> extra '$name': uploading checkout files"
        upload_addon_files "$path" "$name" "$branch" "extra" \
            || { echo "ERROR: failed to upload extra repo '$name'." >&2; exit 5; }
    fi
}

import_extra_checkouts() {
    [ "${#EXTRA_PATHS[@]}" -gt 0 ] || return 0
    local path name base digest suffix attempt
    local -a paths=()
    local -A bases=() counts=() used=([enterprise]=1 [themes]=1)
    while IFS= read -r -d '' path; do
        base="$(sanitize_addon_name "$path")"
        [ -n "$base" ] || continue
        paths+=("$path")
        bases["$path"]="$base"
        counts["$base"]=$(( ${counts[$base]:-0} + 1 ))
        used["$base"]=1
    done < <(printf '%s\0' "${!EXTRA_PATHS[@]}" | LC_ALL=C sort -z)

    # Reserve every natural name before generating alternatives. If multiple
    # paths share a natural name, none can safely claim an archive staged there.
    for base in "${!counts[@]}"; do
        case "$base" in enterprise|themes) continue ;; esac
        if [ "${counts[$base]}" -gt 1 ] &&
           [[ "$done_addons" == *" $base "* || "$done_remote" == *" $base "* ]]; then
            ambiguous_addon_staging "$base"
        fi
    done
    for path in "${paths[@]}"; do
        base="${bases[$path]}"
        name="$base"
        if [[ "$base" == enterprise || "$base" == themes || "${counts[$base]}" -gt 1 ]]; then
            digest="$(printf '%s' "${path#"$ADDON_SRC"/}" | sha256sum)"
            suffix="-${digest:0:12}"
            name="${base:0:63-${#suffix}}${suffix}"
            attempt=0
            while [[ -n "${used[$name]:-}" ]]; do
                attempt=$((attempt + 1))
                suffix="-${digest:0:12}-$attempt"
                name="${base:0:63-${#suffix}}${suffix}"
            done
            used["$name"]=1
        fi
        import_extra_checkout "$path" "$name"
    done
}

has_addon_modules() {  # a module directly under the checkout or under addons/
    local m
    for m in "$1"/*/__manifest__.py "$1"/*/__openerp__.py \
             "$1"/addons/*/__manifest__.py "$1"/addons/*/__openerp__.py; do
        [ -f "$m" ] && return 0
    done
    return 1
}

import_extra_submodules() {
    # Odoo.sh checks extra repos out as git submodules of the user repo and
    # puts each one holding modules on the addons-path. Without a detectable
    # addons-path, find those submodule roots (a nested .git) directly.
    local user="$ADDON_SRC/user" gitdir dir found=0
    if [ ! -d "$user" ]; then
        echo ">> WARNING: $user not found; skipping extra addon repositories." >&2
        MISSING_ADDONS+=("extra addon repositories ($user not found)")
        return 0
    fi
    while IFS= read -r -d '' gitdir; do
        if [ -z "$gitdir" ]; then
            ADDON_DISCOVERY_WARNINGS+=("incomplete checkout traversal under $user (find failed)")
            break
        fi
        dir="${gitdir%/.git}"
        has_addon_modules "$dir" || continue
        found=1
        collect_addon_dir "$dir"
    done < <(find "$user" -mindepth 2 -name .git -prune -print0 2>/dev/null || printf '\0')
    if [ "$found" = 0 ] && [ "${#ADDON_DISCOVERY_WARNINGS[@]}" = 0 ]; then
        echo ">> extra: no addon submodules found under $user"
    fi
}

inspect_registered_submodules() {
    local repo="$1" record path prefix
    # A missing submodule directory can still resolve to the parent Git repo.
    if ! prefix="$(git -C "$repo" rev-parse --show-prefix 2>/dev/null)" || [ -n "$prefix" ]; then
        return 1
    fi
    while IFS= read -r -d '' record; do
        if [ -z "$record" ]; then
            ADDON_DISCOVERY_WARNINGS+=("could not list registered submodules in $repo")
            break
        fi
        [[ "$record" == "160000 "*$' 0\t'* ]] || continue
        path="$repo/${record#*$'\t'}"
        if ! inspect_registered_submodules "$path"; then
            ADDON_DISCOVERY_WARNINGS+=("submodule $path unavailable for inspection")
        fi
    done < <(git -C "$repo" ls-files --stage -z 2>/dev/null || printf '\0')
}

import_addons() {
    local addons_path category dir branch p
    local -a paths
    ADDON_SRC="$(cd -- "$HOME/src" 2>/dev/null && pwd -P)" || ADDON_SRC="$HOME/src"
    if [ "$WITH_EXTRA" = 1 ]; then
        inspect_registered_submodules "$ADDON_SRC/user" || true
    fi
    addons_path="$(detect_addons_path || true)"
    if [ -n "$addons_path" ]; then
        IFS=',' read -ra paths <<< "$addons_path"
        for p in "${paths[@]}"; do
            collect_addon_dir "$p"
        done
    elif [ "$WITH_EXTRA" = 1 ]; then
        # Some builds hide the daemon arguments and omit addons_path in odoo.conf.
        echo ">> addons-path not found; looking for extra repos under ~/src/user"
        import_extra_submodules
    fi
    import_extra_checkouts

    # Enterprise and themes always live at a predictable place on Odoo.sh.
    for category in enterprise themes; do
        case "$category" in
            enterprise) [ "$WITH_ENTERPRISE" = 1 ] || continue ;;
            themes) [ "$WITH_THEMES" = 1 ] || continue ;;
        esac
        dir="$ADDON_SRC/$category"
        if [[ "$done_addons" == *" $category "* ]]; then
            echo ">> $category: already uploaded, skipping"
        elif [ -d "$dir" ]; then
            dir="$(cd -- "$dir" && pwd -P)"
            branch="$(addon_branch "$dir")"
            echo ">> $category: uploading ($(du -sh "$dir" 2>/dev/null | cut -f1))"
            upload_addon_files "$dir" "$category" "$branch" "$category" \
                || { echo "ERROR: failed to upload $category addons." >&2; exit 5; }
        else
            echo ">> WARNING: $dir not found; skipping $category." >&2
            MISSING_ADDONS+=("$category ($dir not found)")
        fi
    done
}

if [ "$WITH_ENTERPRISE" = 1 ] || [ "$WITH_THEMES" = 1 ] || [ "$WITH_EXTRA" = 1 ]; then
    import_addons
fi

# ---- finalize --------------------------------------------------------------

echo ">> finalizing (restoring database — this can take a few minutes)…"
FINALIZE_URL="${API}/finalize"
if [ "$WITHOUT_FILESTORE" = 1 ]; then
    FINALIZE_URL="${FINALIZE_URL}?without_filestore=1"
else
    FINALIZE_URL="${FINALIZE_URL}?expected_chunks=${EXPECTED_CHUNKS}"
fi
finalize_unknown() {  # why the outcome is unknown
    # Finalize is never retried automatically: once it succeeds, the server
    # has used the token up and cleared the staged parts, so a blind retry
    # would answer "unknown token" and invite a full re-import.
    echo >&2
    echo "ERROR: the result of finalize is unknown: $1." >&2
    echo "       The server may have finished, or may still be finishing, the" >&2
    echo "       import. Open the Templates tab in the Oduflow dashboard and look" >&2
    echo "       for the $(template_ref) before running anything else." >&2
    backup_hint
    echo "       Only re-run the command if the import failed." >&2
    exit 6
}

if ! current_backup="$(backup_identity)" || [[ "$current_backup" != "$initial_backup" ]] ||
   ! cmp -s "$MANIFEST_COPY" "$MANIFEST"; then
    echo "ERROR: the daily backup changed during upload. Nothing was finalized." >&2
    echo "       Start a new import with a different template name once the backup is stable." >&2
    exit 5
fi

# The server's error body is kept on HTTP >= 400: it explains why the riskiest
# step failed.
res="$(api -X POST "$FINALIZE_URL")"
code="${res% *}"; rc="${res#* }"
cp "$RESP_FILE" "$RESULT_FILE"
[ "$code" != 401 ] || auth_rejected
if [[ "$code" == 2?? ]]; then
    [ "$rc" = 0 ] || finalize_unknown "HTTP $code, but the reply did not arrive intact (curl exit $rc)"
    case "$(reply_kind)" in
        foreign) finalize_unknown "unexpected finalize response (not Oduflow JSON): HTTP $code" ;;
        error) echo "ERROR: finalize failed (HTTP $code): $(server_error)" >&2; exit 6 ;;
    esac
    finalized="$(json_field "$RESULT_FILE" 'd["result"].get("template_name") or ""')"
    published="$(json_field "$RESULT_FILE" 'd["result"].get("backup_datetime_utc") or ""')"
    if [[ -z "$finalized" || "$finalized" != "$TEMPLATE_NAME" ||
          ( -n "$published" && -n "$local_backup" && "$published" != "$local_backup" ) ]]; then
        finalize_unknown "the server did not confirm the expected template and backup"
    fi
elif [ "$code" = 000 ]; then
    finalize_unknown "no reply from the server (curl exit $rc)"
elif [ "$(reply_kind)" = error ]; then
    # Oduflow's own refusal: the reason is definite.
    echo "ERROR: finalize failed (HTTP $code): $(server_error)" >&2
    exit 6
else
    # A gateway timeout (504, 524) or a proxy page says nothing about the
    # restore still running behind it.
    finalize_unknown "HTTP $code from something in front of Oduflow: $(server_error)"
fi

python3 -c 'import sys,json
r=json.load(open(sys.argv[1]))["result"]
print(">> Done — template ready:", r.get("template_name"))
if r.get("backup_datetime_utc"):
    print("   Backup (UTC):", r["backup_datetime_utc"])
print("   DB:", r.get("template_db"), " restore:", r.get("restore_seconds"), "s")
filestore = {
    "imported": "imported",
    "kept": "not imported — the template keeps its existing filestore",
    "none": "not included",
}.get(r.get("filestore"))
if filestore:
    print("   Filestore:", filestore)
warnings = r.get("addon_warnings") or []
if warnings:
    print(">> Addon warnings:")
    for warning in warnings:
        name = warning.get("name") or "unknown"
        action = warning.get("action") or "warning"
        reason = warning.get("reason") or "No reason reported."
        print("   WARNING:", name, "—", action, "—", reason)' "$RESULT_FILE"

if [ "${#MISSING_ADDONS[@]}" -gt 0 ]; then
    echo ">> WARNING: requested addons were NOT imported:"
    for missing in "${MISSING_ADDONS[@]}"; do
        echo "   - $missing"
    done
fi

if [ "${#ADDON_DISCOVERY_WARNINGS[@]}" -gt 0 ]; then
    echo ">> WARNING: extra addon discovery was incomplete:"
    for warning in "${ADDON_DISCOVERY_WARNINGS[@]}"; do
        echo "   - $warning"
    done
fi
