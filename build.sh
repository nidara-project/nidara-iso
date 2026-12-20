#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# build.sh — build the Nidara ISO.
#
#     sudo ./build.sh [-o OUTPUT_DIR] [-w WORK_DIR] [-L LOCAL_PKG_DIR] [-O OFFLINE_REPO]
#
# Wraps `mkarchiso` with the one thing it cannot do for us: establishing trust
# in the [nidara] repo's signing key on the BUILD host. The profile registers
# that repo with `SigLevel = Required`, so pacstrap refuses to pull the desktop
# unless pacman's keyring here holds the key — locally signed, not merely
# imported (an imported-but-unsigned key is ignored, silently, and the failure
# reads as "signature from unknown trust").
#
# Requires: archiso (extra). Root, because mkarchiso mounts and loop-mounts.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROFILE="$REPO_DIR/profile"
OUT="$REPO_DIR/out"
WORK="$REPO_DIR/work"
LOCAL_PKGS=""
OFFLINE=""
KEY_FPR=80B0AC8C36A43611A8619959B06B716279F755A9

while getopts 'o:w:L:O:h' opt; do
    case "$opt" in
        o) OUT="$OPTARG" ;;
        w) WORK="$OPTARG" ;;
        O) OFFLINE="$(realpath -e -- "$OPTARG")" ;;
        L) LOCAL_PKGS="$(cd "$OPTARG" && pwd)" ;;
        h) sed -n '2,20p' "$0"; exit 0 ;;
        *) exit 1 ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "build.sh must run as root (mkarchiso mounts filesystems)." >&2; exit 1; }
command -v mkarchiso >/dev/null || { echo "archiso is not installed: pacman -S archiso" >&2; exit 1; }

if [[ -n "$OFFLINE" ]]; then
    if [[ "$OFFLINE/" == "$(realpath -m "$WORK")/"* ]]; then
        echo "Keep the offline repository outside the disposable work directory." >&2
        exit 1
    fi
fi

# ── a work directory from an earlier build is a SILENT no-op ─────────────────
#
# Every step of mkarchiso is `_run_once`: it writes a marker file into the work
# directory and is skipped if that marker is already there. So re-running with the
# same `-w` does **nothing at all** — no pacstrap, no squashfs, no ISO — and exits
# 0 after five lines of option validation, leaving the PREVIOUS image sitting in
# out/ where a `ls -lh` at the end presents it as the result.
#
# That is the worst shape a failure can have: "I rebuilt the ISO with the fix"
# builds nothing, says Done, and hands you the image from before the fix. It was
# caught on 2026-09-04 only because the -L verification compared bytes and found
# the airootfs was three hours old; nothing else would have noticed.
#
# ⚠️ Removed rather than refused. A work directory is disposable by construction
# (mkarchiso will delete it itself given -r) and asking somebody to type an rm
# before every build is a rule that gets aliased away. Resuming a half-finished
# build is the one thing this gives up; that is what calling mkarchiso directly
# is for, and it is not what anybody runs build.sh to do.
if compgen -G "$WORK/base.*" >/dev/null 2>&1 || compgen -G "$WORK/iso.*" >/dev/null 2>&1; then
    echo "==> A previous build left $WORK behind. Removing it, or mkarchiso would skip"
    echo "    every step it has already done and produce nothing."
    rm -rf -- "${WORK:?}"
fi

if ! pacman-key --list-keys "$KEY_FPR" &>/dev/null; then
    echo "==> Trusting the nidara-repo signing key on this build host..."
    # `--init` first, and not only for the sake of a bare machine: the
    # archlinux:latest container arrives with a POPULATED keyring but no local
    # signing key, so `--lsign-key` dies there with "no secret key available to
    # sign with" — after the import has already succeeded, which is what makes
    # it read like a bad key rather than a missing one. Idempotent: on a machine
    # that has the key it does nothing.
    pacman-key --init
    pacman-key --add "$PROFILE/nidara-repo.gpg"
    pacman-key --lsign-key "$KEY_FPR"
fi

# ── the repository's address is written in three places and they must agree ───
#
# It used to be written twice, in two files that were byte-identical, so nobody
# could get it wrong. Since the address moved into a package-owned mirrorlist
# (so it can be CORRECTED on machines that already exist) the three copies have
# three different jobs and three different shapes, and none of them can be
# derived from the others:
#
#   pacman.conf                  a literal Server =, because the BUILD HOST
#                                resolves it and has no Nidara file
#   airootfs/etc/pacman.d/…      what the LIVE system reads through its Include
#   base.json, command 1         what the INSTALLER writes on the target before
#                                its first pacman call
#
# A disagreement is silent in the worst way: the build works, the live session
# works, and the installed machine points at a repository that is not there.
# (A fourth copy lives in nidara-repo's nidara-release PKGBUILD. That one is
# deliberately NOT checked here — it is the address that WINS, by design, since
# the whole point is that a package can move it.)
ADDR_MIRRORLIST="$(sed -n 's/^Server *= *//p' \
                   "$PROFILE/airootfs/etc/pacman.d/nidara-mirrorlist" | head -1)"
ADDR_INSTALLER="$(grep -o "Server = https://[^']*" \
                  "$PROFILE/airootfs/usr/share/nidara-installer/base.json" \
                  | sed 's/^Server = //' | head -1)"
ADDR_BUILD="$(sed -n '/^\[nidara\]/,/^\[/p' "$PROFILE/pacman.conf" \
              | sed -n 's/^Server *= *//p' | head -1)"

if [ "$ADDR_MIRRORLIST" != "$ADDR_BUILD" ] || [ "$ADDR_INSTALLER" != "$ADDR_BUILD" ]; then
    echo >&2
    echo "  [ERR] the [nidara] address disagrees between the three places that carry it:" >&2
    echo "        profile/pacman.conf                       $ADDR_BUILD" >&2
    echo "        airootfs/etc/pacman.d/nidara-mirrorlist   $ADDR_MIRRORLIST" >&2
    echo "        base.json (the installer's first command) $ADDR_INSTALLER" >&2
    echo >&2
    echo "        All three must be the same string, \$arch included." >&2
    exit 1
fi

# ── the packages WE publish are the only ones that can be missing on purpose ──
#
# Everything else in packages.x86_64 comes from Arch, where a missing name means
# a typo. Ours come from [nidara], which serves whatever release nidara-repo's
# `pins.env` points at — so a package can be perfectly correct here, exist in
# nidara-desktop's tree, and still not be there, because the pinned tag predates
# it. That is not hypothetical: `nidara-installer` was added to the desktop's
# PKGBUILD (as a split package) the day AFTER the release that is pinned, so for
# five days the repo served three packages and this file named a fourth.
#
# mkarchiso does report it — as `error: target not found: nidara-installer`,
# after setup, which reads exactly like a misspelling and sends you to the wrong
# repository to look. This says which one it is, and what to do.
#
# Derived, not a fourth list: every package this project publishes is called
# `nidara*`, so the check reads the profile's own files and needs no list of its
# own to fall out of date.
NIDARA_SERVER="$(sed -n '/^\[nidara\]/,/^\[/p' "$PROFILE/pacman.conf" \
                 | sed -n 's/^Server *= *//p' | head -1)"
NIDARA_SERVER="${NIDARA_SERVER//\$arch/x86_64}"
WANT="$(grep -E '^nidara' "$PROFILE/packages.x86_64" || true)"

# The check itself: ask the repository what it serves, before mkarchiso spends
# twelve minutes asking the same question at pacstrap. `nidara.db` is a gzipped
# tar holding one directory per package (`<name>-<pkgver>-<pkgrel>/desc`), so
# the names it serves are a `tar -tf` away — no pacman, no local state to
# trust or to distrust. It runs AFTER the address agreement above on purpose:
# a mistyped `Server =` gets its own [ERR] there, instead of a confusing
# "could not fetch" here.
#
# ⚠️ The fetch, the parse and the nonempty test are ONE condition, because this
# script runs `set -euo pipefail`: `curl -f` guards the HTTP status, not the
# body — a captive portal answers 200 with HTML — and a `tar` failing outside
# the `if` would abort the build with no warning and the temp file left
# behind. Anything that does not yield a nonempty listing lands in the same
# warning, because this check is a convenience built on the same network the
# build is about to use: a host that cannot reach the repository at all has
# bigger problems coming, and a transient error must not stop a build pacstrap
# would have completed.
_db="$(mktemp)"
_have=""
_missing=""
if curl -fsSL --max-time 30 "$NIDARA_SERVER/nidara.db" -o "$_db" \
   && _have="$(tar -tf "$_db" | sed -n 's|/desc$||p' | sed 's/-[^-]*-[^-]*$//' | sort -u)" \
   && [ -n "$_have" ]
then
    # Compared by NAME, not by glob: a `nidara-apps-extra` sitting in the -L
    # directory would satisfy a `nidara-apps-*` pattern without providing
    # `nidara-apps`. The strip is the mirror of the one above: a package
    # filename is <name>-<pkgver>-<pkgrel>-<arch>.pkg.tar.*, and neither
    # pkgver nor pkgrel can carry a hyphen.
    _local=""
    if [ -n "$LOCAL_PKGS" ]; then
        shopt -s nullglob
        for _f in "$LOCAL_PKGS"/*.pkg.tar.*; do
            _local="$_local$(basename -- "$_f" | sed 's/-[^-]*-[^-]*-[^-]*\.pkg\.tar\.[^.]*$//')
"
        done
        shopt -u nullglob
    fi
    while IFS= read -r _pkg; do
        [ -n "$_pkg" ] || continue
        grep -qxF "$_pkg" <<< "$_have" && continue
        if [ -n "$_local" ] && grep -qxF "$_pkg" <<< "$_local"; then
            continue
        fi
        _missing="${_missing:+$_missing }$_pkg"
    done <<< "$WANT"
else
    echo "==> WARNING: could not read $NIDARA_SERVER/nidara.db — skipping the"
    echo "    pre-build check of the nidara-* packages. If one is missing, pacstrap"
    echo "    will still fail with 'target not found', after setup."
fi
# Kept for the candidate record at the end: the [nidara] database this build
# was checked against, so the record can name the commit each package came from.
mkdir -p "$WORK"
mv -f -- "$_db" "$WORK/nidara.db.seen" 2>/dev/null || rm -f "$_db"

# A missing name FAILS the build rather than warning and continuing, because
# it is not a risk but a certainty: left to run, pacstrap dies with
# `error: target not found` — the same fact, minutes later, worded like a
# misspelling. The one deliberate exception is `-L`, handled above: a local
# package carrying the missing name satisfies the check, because pacstrap
# will find it in [nidara-local].
if [ -n "$_missing" ]; then
    echo >&2
    echo "  [ERR] [nidara] does not serve these packages, and no other repository can:" >&2
    for _pkg in $_missing; do echo "          $_pkg" >&2; done
    echo >&2
    echo "        The name is right; the RELEASE is old. [nidara] serves whatever tag" >&2
    echo "        nidara-repo's pins.env points at, and that tag predates the package." >&2
    echo "        Cut the release and move the pin — or build the package locally and" >&2
    echo "        pass it with -L, which exists for exactly this." >&2
    echo >&2
    exit 1
fi

# The live medium's config must PARSE. An Include naming a file that is not
# there is not a missing repo — it is a hard error on every pacman invocation,
# `pacman-key` included, which is how the target trusts this repo's key. A live
# session where nothing involving pacman works at all is worth four lines here.
#
# ⚠️ The Include is an ABSOLUTE path, and `pacman-conf` resolves it against the
# root it is running on — THIS HOST, which has no /etc/pacman.d/nidara-mirrorlist
# and is not supposed to. Checking the file as-is would fail on every build host
# in the world. So the check rewrites the Include to point at the copy the medium
# actually ships, which is the file the live system will read at that path.
_livecheck="$(mktemp)"
sed "s|^Include *= */etc/pacman.d/nidara-mirrorlist|Include = $PROFILE/airootfs/etc/pacman.d/nidara-mirrorlist|" \
    "$PROFILE/airootfs/etc/pacman.conf" > "$_livecheck"
if ! pacman-conf --config "$_livecheck" --repo nidara >/dev/null 2>&1; then
    echo >&2
    echo "  [ERR] the LIVE pacman.conf does not parse, or has no [nidara]:" >&2
    echo "        $PROFILE/airootfs/etc/pacman.conf" >&2
    echo >&2
    pacman-conf --config "$_livecheck" --repo nidara >/dev/null || true
    rm -f "$_livecheck"
    exit 1
fi
rm -f "$_livecheck"


# ── an unreleased package can be put in front of the published one (-L) ──────
#
# The image installs `nidara-installer` (and the desktop) from [nidara], which
# nidara-repo builds from the tag in its `pins.env`. That is right for a real
# image and wrong for testing: an unreleased change to the installer cannot reach
# a medium at all without cutting a release first, which is a preposterous price
# for a change that is being tested precisely because nobody wants to release it
# yet. It is why installer changes had been tested by copying a bundle into a
# running live session by hand — faithful to the code, not to the artifact.
#
# `-L <dir>` puts locally built packages in a repository of their own, listed
# BEFORE every other repository, and hands mkarchiso a pacman.conf that has it.
#
# ⚠️ THIS PRODUCES A TEST IMAGE. It is unsigned (`SigLevel = Optional TrustAll`,
# because a locally built package is not signed by the release key), it contains
# code that is in nobody's git history, and it must not be published. The banner
# below says so and the summary at the end repeats it.
#
# ⚠️ The local package is expected to carry a STAMPED pkgrel
# (`0.11.0-1.<epoch>`, written by nidara-desktop's build-installer-pkg.sh), so it
# wins on version rather than on where it sits in this list, and its filename can
# never collide with a published one in the shared pacman cache. Both of those
# were learned the hard way on 2026-09-04: an unstamped local package with the
# same name as a cached published one made pacman abort the whole pacstrap with
# `is corrupted (invalid or corrupted package (checksum))` — about a cache that
# was fine.
#
# The order still matters as a belt, and the byte comparison after the build stays
# regardless. It is what caught BOTH failures of that day, and neither was the one
# it was written for: the first was a stale work directory, the second the cache
# collision. A check that only ever confirms the hypothesis it was built from is
# not worth much; this one kept answering a question nobody had asked yet.
PACMAN_CONF="$PROFILE/pacman.conf"
LOCAL_REPO=""
if [ -n "$LOCAL_PKGS" ]; then
    shopt -s nullglob
    local_pkg_files=("$LOCAL_PKGS"/*.pkg.tar.*)
    shopt -u nullglob
    [ "${#local_pkg_files[@]}" -gt 0 ] || {
        echo "  [ERR] -L $LOCAL_PKGS holds no *.pkg.tar.* files" >&2; exit 1; }

    LOCAL_REPO="$WORK/local-repo"
    rm -rf "$LOCAL_REPO"; mkdir -p "$LOCAL_REPO"
    cp -- "${local_pkg_files[@]}" "$LOCAL_REPO/"
    repo-add "$LOCAL_REPO/nidara-local.db.tar.gz" "$LOCAL_REPO"/*.pkg.tar.* >/dev/null

    # Inserted immediately BEFORE the first repository section, so it wins any
    # name that also exists in core/extra or [nidara] — and after [options],
    # which pacman requires first. One insertion into the profile's own file
    # rather than a reconstruction of it: a rebuilt pacman.conf is a second copy
    # of the build's repository list, and the two would drift.
    PACMAN_CONF="$WORK/pacman.local.conf"
    awk -v repo="$LOCAL_REPO" '
        /^\[/ && $0 != "[options]" && !inserted {
            print "[nidara-local]"
            print "SigLevel = Optional TrustAll"
            print "Server = file://" repo
            print ""
            inserted = 1
        }
        { print }
        END { if (!inserted) { print "pacman.conf has no repository section" > "/dev/stderr"; exit 1 } }
    ' "$PROFILE/pacman.conf" > "$PACMAN_CONF"

    echo
    echo "  ############################################################"
    echo "  #  TEST IMAGE — built with unsigned local packages:"
    for f in "${local_pkg_files[@]}"; do echo "  #    $(basename -- "$f")"; done
    echo "  #  Do not publish it and do not hand it to anybody."
    echo "  ############################################################"
    echo
fi

if [[ -n "$OFFLINE" ]]; then
    python3 -B "$REPO_DIR/offline_repo.py" --verify "$OFFLINE"
    python3 -B "$REPO_DIR/prepare_offline.py" "$OFFLINE" "$WORK"
    PROFILE="$WORK/offline-profile"
fi

# ── the build keeps a copy of what it said ───────────────────────────────────
#
# mkarchiso writes to stdout and nowhere else, so until now the only record of a
# twelve-minute build was the terminal it ran in — gone with the scrollback, and
# unreadable by anyone not sitting at it. That is not a convenience: on
# 2026-09-02 three real `ERROR:` lines from mkinitcpio rode inside a wall of
# ~15 harmless `Possibly missing firmware for module:` warnings and survived
# THREE images, because nobody could re-read the wall afterwards.
mkdir -p "$OUT" "$REPO_DIR/logs"
LOG="$REPO_DIR/logs/build-$(date +%Y%m%d-%H%M%S).log"
echo "==> mkarchiso: $PROFILE -> $OUT"
echo "==> log: $LOG"
# Which images this run produced, and not "the newest one in out/": the output
# directory keeps previous builds, and the one thing the gate below must never
# do is quarantine an image it did not make.
STAMP="$(mktemp)"

# reject — moves the images THIS run produced to out/rejected/ and prints where.
# Nothing is deleted: a rejected image is evidence. The caller says why, and exits.
reject() {
    local produced iso
    mapfile -t produced < <(find "$OUT" -maxdepth 1 -type f -name '*.iso' -newer "$STAMP")
    [ "${#produced[@]}" -gt 0 ] || return 0
    mkdir -p "$OUT/rejected"
    mv -- "${produced[@]}" "$OUT/rejected/"
    [ -n "${SUDO_USER:-}" ] && chown -R "$SUDO_USER:" "$OUT/rejected" 2>/dev/null
    echo >&2
    echo "  The image this build produced was moved out of the way:" >&2
    for iso in "${produced[@]}"; do
        printf '      %s\n' "$OUT/rejected/$(basename -- "$iso")" >&2
    done
}
#
# ⚠️ And the status is CAUGHT, not left to `set -e`. The read-back below is most
# needed on a build that FAILED, and `set -e` would kill the script before it
# ran — which is exactly what happened on the two failed builds of 2026-09-02.
set +e
mkarchiso -v -C "$PACMAN_CONF" -w "$WORK" -o "$OUT" "$PROFILE" 2>&1 | tee "$LOG"
mkarchiso_status=${PIPESTATUS[0]}
set -e

# The log belongs to whoever ran sudo, not to root — it is theirs to read, grep
# and delete without another sudo.
#
# ⚠️ The trailing colon is load-bearing. `chown user file` sets the OWNER and
# leaves the GROUP alone, so under sudo the file comes out `angel:root` — right
# owner, root group, write access unaffected, and therefore invisible until
# something reads the group. `user:` means "and that user's login group". This
# is the same defect nidara-desktop #376 fixed in nidara-setup, reproduced here
# within the week; it is worth the four lines because nothing warns you.
[ -n "${SUDO_USER:-}" ] && chown "$SUDO_USER:" "$LOG" "$REPO_DIR/logs" 2>/dev/null

# ── and then it reads it back, because the wall is where a defect hides ───────
#
# Two classes, and the whole point is that they look alike in the scrollback:
#
#   NOISE   `==> WARNING: Possibly missing firmware for module: …` — mkinitcpio,
#           on every Arch machine that regenerates an initramfs. Counted, not
#           printed.
#   NOISE   the three keyring errors of the final `pacman -Q --sysroot` step,
#           which are the design (see README / CLAUDE.md trap 4).
#   SIGNAL  everything else that says ERROR — a hook that could not find its
#           files, an initramfs closing with "the image may not be complete".
echo
fw=$(grep -c 'Possibly missing firmware for module' "$LOG" || true)
signal="$(grep -nE '==> ERROR|errors were encountered during the build|^error:' "$LOG" \
          | grep -vE 'key "[0-9A-F]{40}" is unknown|keyring is not writable' || true)"
echo "==> Read back from the log: $fw firmware warnings (harmless, expected)."
if [ -n "$signal" ]; then
    echo
    echo "  ⚠️  and these, which are NOT:"
    echo
    printf '%s\n' "$signal" | sed 's/^/      /'
    echo
    echo "      mkinitcpio reports these and carries on, so mkarchiso may still say 0;"
    echo "      the image is rejected below either way."
else
    echo "==> Nothing else said ERROR."
fi

if [ "$mkarchiso_status" -ne 0 ]; then
    echo
    echo "==> mkarchiso failed (exit $mkarchiso_status). The log above is kept at:"
    echo "    $LOG"
    rm -f "$STAMP"
    exit "$mkarchiso_status"
fi

# ── and the image is not handed over until archinstall accepts its own half ───
#
# `packages.x86_64` names `archinstall` with no version, so building a new image
# silently takes whatever was current that day — and the installer hands it the
# whole product configuration. `check-base-config.sh` runs the archinstall that
# is IN this image against the base.json that is in it; see its header for why
# --dry-run alone is not enough to trust the answer.
#
# ⚠️ It runs after the build because that is when the pair exists in one place.
# The ISO is therefore already written when the answer arrives, which is exactly
# why a failure MOVES it: an image whose installer would skip half of what it was
# told cannot be left sitting in out/ next to good ones, one `dd` away from a
# machine. Nothing is deleted — it goes to out/rejected/, and the path is printed.
# ── and, with -L, the local package is proved to be the one that LANDED ──────
#
# Repository order is a request, not a receipt. The local package and the
# published one share a name and a version, so if the order were ever wrong — a
# section inserted in the wrong place, a repo cached from a previous run — the
# build would succeed and produce an image of the RELEASED installer while
# everything on screen said otherwise. That is the failure this whole flag exists
# to avoid, so it is checked rather than assumed: every file the local package
# owns is compared, byte for byte, against the file of that name in the image.
if [ -n "$LOCAL_PKGS" ]; then
    echo
    echo "==> Proving the local packages are the ones in the image"
    _airootfs="$WORK/x86_64/airootfs"
    _tmpx="$(mktemp -d)"
    _mismatch=0
    for _pkg in "$LOCAL_REPO"/*.pkg.tar.*; do
        rm -rf "${_tmpx:?}"/..?* "${_tmpx:?}"/.[!.]* "${_tmpx:?}"/* 2>/dev/null || true
        bsdtar -C "$_tmpx" -xf "$_pkg"
        while IFS= read -r -d '' _f; do
            _rel="${_f#"$_tmpx"/}"
            case "$_rel" in .PKGINFO|.BUILDINFO|.MTREE|.INSTALL) continue ;; esac
            if ! cmp -s "$_f" "$_airootfs/$_rel"; then
                echo "  [ERR] /$_rel in the image is NOT the copy from $(basename -- "$_pkg")" >&2
                _mismatch=1
            fi
        done < <(find "$_tmpx" -type f -print0)
        echo "    $(basename -- "$_pkg")"
    done
    rm -rf "$_tmpx"
    if [ "$_mismatch" -ne 0 ]; then
        echo >&2
        echo "  The image does not carry the local package. The image is NOT what -L" >&2
        echo "  asked for; do not test against it." >&2
        echo >&2
        echo "  What to look at, in order — and do not assume the first one:" >&2
        echo "    · is the airootfs from THIS run? \`ls -l $WORK/base._make_packages\`" >&2
        echo "    · did the local repo win? \`pacman-conf --config $PACMAN_CONF --repo-list\`" >&2
        echo "    · is the package in it? \`ls $LOCAL_REPO\`" >&2
        reject
        rm -f "$STAMP"
        exit 1
    fi
fi

# ── an image whose build said ERROR is not handed over either ─────────────────
#
# Until 2026-10-12 the read-back above only PRINTED the signal: mkinitcpio reports
# an initramfs that "may not be complete" and carries on, mkarchiso exits 0, and
# the image reached `Done` and the workflow's upload like a good one (#35). A
# line the read-back calls signal is now a rejected image. If a new line turns out
# to be harmless, the fix is to name it as NOISE in the read-back, with the
# reason — never to let signal through.
if [ -n "$signal" ]; then
    echo >&2
    echo "==> [ERR] the build log says ERROR (above): the image is not handed over." >&2
    reject
    echo "  Read the lines above in $LOG; an initramfs that may be incomplete may not boot." >&2
    rm -f "$STAMP"
    exit 1
fi

echo
if [[ -n "$OFFLINE" ]]; then
    mapfile -t _offline_images < <(find "$OUT" -maxdepth 1 -type f -name '*.iso' -newer "$STAMP")
    if ! python3 -B "$REPO_DIR/prepare_offline.py" --check-live "$WORK/x86_64/airootfs" "${_offline_images[@]}"; then
        reject
        exit 1
    fi
fi
if ! "$REPO_DIR/check-base-config.sh" "$WORK/x86_64/airootfs"; then
    reject
    echo >&2
    echo "  It boots and it installs. What it installs is not what base.json says." >&2
    rm -f "$STAMP"
    exit 1
fi

# ── and every image leaves a record of what it was built from ────────────────
#
# A bug report against "the ISO from Tuesday" has to point at ONE build, and the
# image cannot say what it is: the date in its name is the day, not the inputs.
# So beside each image goes <image>.record — what went into it, in plain text
# (desktop #791):
#
#   · this repository's commit, and whether the tree had uncommitted changes;
#   · nidara-repo's main at build time, and the sha256 of the [nidara] database
#     the build was checked against;
#   · for each nidara-* package on the medium, the nidara-desktop commit it was
#     built from — the `<package>.source` record nidara-repo publishes beside it
#     (absent for nidara-repo's own packages, which come from its own tree);
#   · every package on the medium, with its version.
#
# ⚠️ It describes the MEDIUM. The installed system downloads its packages when it
# is installed (nidara-iso#20), so two installs from one image a week apart can
# differ; the gate's walks record the installed set separately.
#
# Nothing in it is fetched without saying so: a line that could not be known
# says "unknown", it is never left out — a record missing a line reads as a
# record of something that was not there.
_record_value() { [ -n "$1" ] && printf '%s' "$1" || printf 'unknown'; }
mapfile -t _produced < <(find "$OUT" -maxdepth 1 -type f -name '*.iso' -newer "$STAMP")
rm -f "$STAMP"
_root="$WORK/x86_64/airootfs"
_iso_commit="$(git -C "$REPO_DIR" rev-parse HEAD 2>/dev/null || true)"
_iso_dirty=""
[ -n "$(git -C "$REPO_DIR" status --porcelain --untracked-files=no 2>/dev/null)" ] && _iso_dirty=" (+ uncommitted changes)"
_repo_main="$(git ls-remote https://github.com/nidara-project/nidara-repo refs/heads/main 2>/dev/null | cut -f1 || true)"
_db_sha=""
[ -s "$WORK/nidara.db.seen" ] && _db_sha="$(sha256sum "$WORK/nidara.db.seen" | cut -d' ' -f1)"
for _iso in "${_produced[@]}"; do
    _rec="$_iso.record"
    {
        echo "# What $(basename -- "$_iso") was built from — nidara-iso build.sh"
        echo "image:          $(basename -- "$_iso")"
        echo "sha256:         $(sha256sum "$_iso" | cut -d' ' -f1)"
        if [[ -n "$OFFLINE" ]]; then
            echo "offline manifest SHA256: $(sha256sum "$WORK/iso/nidara/manifest.json" | cut -d' ' -f1)"
        fi
        echo "built:          $(date -u +%Y-%m-%dT%H:%M:%SZ) on $(uname -n)"
        if [ -n "$LOCAL_PKGS" ]; then
            echo "kind:           TEST IMAGE — unsigned local packages from $LOCAL_PKGS; not a candidate"
        else
            echo "kind:           candidate"
        fi
        echo "nidara-iso:     $(_record_value "$_iso_commit")$_iso_dirty"
        echo "nidara-repo:    main at build time $(_record_value "$_repo_main")"
        echo "[nidara] db:    $NIDARA_SERVER/nidara.db sha256 $(_record_value "$_db_sha")"
        echo
        echo "# nidara-* packages on the medium, and the nidara-desktop commit each was built from"
        for _d in "$_root"/var/lib/pacman/local/nidara*/; do
            [ -f "$_d/desc" ] || continue
            _name="$(sed -n '/^%NAME%$/{n;p;q}' "$_d/desc")"
            _ver="$(sed -n '/^%VERSION%$/{n;p;q}' "$_d/desc")"
            _arch="$(sed -n '/^%ARCH%$/{n;p;q}' "$_d/desc")"
            _src=""
            if [ -n "$LOCAL_PKGS" ] && ls "$LOCAL_PKGS/$_name-$_ver-"*.pkg.tar.* >/dev/null 2>&1; then
                _src="local package (not published)"
            else
                _r="$(curl -fsS --max-time 20 "$NIDARA_SERVER/$_name-$_ver-$_arch.source" 2>/dev/null | head -1 | tr -d '[:space:]' || true)"
                if [[ "$_r" =~ ^[0-9a-f]{40}$ ]]; then _src="nidara-desktop $_r"
                else _src="no .source published (nidara-repo's own tree, or not recorded)"; fi
            fi
            printf '%-24s %-16s %s\n' "$_name" "$_ver" "$_src"
        done
        echo
        echo "# every package on the medium"
        pacman --root "$_root" --dbpath "$_root/var/lib/pacman" -Q 2>/dev/null
    } > "$_rec"
    [ -n "${SUDO_USER:-}" ] && chown "$SUDO_USER:" "$_rec" 2>/dev/null
    echo "==> record: $_rec"
done

echo
echo "==> Done:"
ls -lh "$OUT"
if [ -n "$LOCAL_PKGS" ]; then
    echo
    echo "  ⚠️  TEST IMAGE: built with unsigned local packages from $LOCAL_PKGS."
    echo "      Do not publish it. A real image is a plain \`sudo ./build.sh\`."
fi
