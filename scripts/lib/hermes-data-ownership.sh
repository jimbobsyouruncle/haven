#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/lib/hermes-data-ownership.sh
# PURPOSE (plain English):
#   The ONE rule for which hermes_data entries may be owned by a UID other than
#   HAVEN_UID. Source it; do not run it.
#
#   scripts/check-hermes-nonroot.sh (the install.sh preflight) sources it.
#   doctor.sh carries the same function; scripts/test-hermes-nonroot-preflight.sh
#   fails if the two bodies ever differ, so the preflight and doctor cannot
#   disagree about what counts as foreign.
#
#   Counts only: nothing here prints a path or a name.
# ---------------------------------------------------------------------------

# hermes_data_ownership_counts DIR UID -- prints "<foreign> <guard>".
# <foreign> counts entries under DIR (DIR included) not owned by UID. Earlier
# revisions of install.sh placed each profile's agent-hooks/ directory and
# agent-hooks/secret-guard.py root-owned 0755. The guard now ships in the image
# (#365); install.sh leaves these legacy copies in place (inert under the image
# layer). While they remain (or after a restore of an older backup) exactly those
# paths, owned by uid 0, with mode exactly 0755 and of the expected type
# (directory, regular file), are counted as <guard> instead. A guard entry with any other owner, mode or type
# (a symlink, a setuid bit, a uid-1000 copy) stays <foreign>. Counts only.
hermes_data_ownership_counts() {
  local dir="$1" uid="$2" entry e_uid e_mode e_type e_rel foreign=0 guard=0
  # Profiles whose name starts with a dot are skipped by the installer.
  local dir_re='^profiles/[^/.][^/]*/agent-hooks$'
  local file_re='^profiles/[^/.][^/]*/agent-hooks/secret-guard\.py$'
  while IFS= read -r -d '' entry; do
    # Split by parameter expansion, not read: a name may hold any byte but
    # NUL, including spaces and newlines.
    e_uid="${entry%% *}";  entry="${entry#* }"
    e_mode="${entry%% *}"; entry="${entry#* }"
    e_type="${entry%% *}"; e_rel="${entry#* }"
    if [[ "$e_uid" == 0 && "$e_mode" == 755 ]] &&
       { [[ "$e_type" == d && "$e_rel" =~ $dir_re ]] ||
         [[ "$e_type" == f && "$e_rel" =~ $file_re ]]; }; then
      guard=$(( guard + 1 ))
    else
      foreign=$(( foreign + 1 ))
    fi
  done < <(find "$dir" ! -uid "$uid" -printf '%U %m %y %P\0' 2>/dev/null)
  printf '%s %s\n' "$foreign" "$guard"
}
