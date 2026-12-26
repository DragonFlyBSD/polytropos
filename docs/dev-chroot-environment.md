# Dev Chroot Environment

`bin/dportsv3 dev-env` creates a throwaway DragonFly chroot for port
development while reusing cached inputs.

Current scope:

- backend: `chroot` only
- rootfs source: a `DragonFly-x86_64-*.world.tar.gz` from Avalon's releases,
  by default the newest of the host's version (see [Which world](#which-world))
- DeltaPorts source: cached mirror plus env-local writable `master` checkout,
  landing at `/work/DeltaPorts`
- polytropos source: cached mirror of your own tool checkout plus an env-local
  checkout at `/work/polytropos`, on whatever branch the host checkout is on
- FreeBSD ports source: persistent mirror plus env-local git checkout for the
  target branch, which stays on its commit until you move it (see Update)
- DPorts source: persistent mirror, exported into the env and used as
  `--lock-root`
- Host distfiles: mounted into the env at `/usr/distfiles` by default so
  repeated runs can share fetched distfiles
- dsynth: generated config in the env, using the composed tree as its ports
  directory and `/work/dsynth/` for build outputs

## Requirements

- run as `root`
- host commands: `tar`, `git`, `chroot`, `mount_null`, `mount_procfs`
- network access to Avalon, the FreeBSD ports git remote, and the DPorts git
  remote
- both host checkouts named: the ports tree via `--delta-root` or
  `$DPORTS_DEV_DELTA_ROOT`, and this tool via `--tool-root` or
  `$DPORTS_DEV_TOOL_ROOT`. Invoking through `bin/dportsv3` sets the latter for
  you, so in practice only the ports tree needs naming.

Both are mirrored from your local working trees rather than from a remote, so
an env exercises the tool work in front of you. Only committed state
propagates; `create` refuses a dirty checkout unless you pass `--allow-dirty`.

## Create One Environment

```bash
sudo bin/dportsv3 dev-env create --target @2026Q2 --origin editors/vim --shell
```

This will:

1. choose a DragonFly world archive on Avalon, before anything is created
   (see [Which world](#which-world)),
2. cache the downloaded archive,
3. build or reuse a provisioned base directly from the cached archive,
4. refresh cached mirrors for DeltaPorts, polytropos, FreeBSD ports, and
   DPorts,
5. mount the provisioned base read-only and add per-env writable overlays,
6. clone env-local DeltaPorts (into `work/ports-main`, with `work/DeltaPorts`
   linked to it), polytropos and FreeBSD ports from cached mirrors, and export
   the DPorts tree into the env,
7. run `cd /usr && make pkg-bootstrap` when `pkg` is missing, then bootstrap a
   few development tools and the default runtime profile inside the chroot
   (see [pkg options](#pkg-options) for passing `-o` to those pkg calls),
8. generate `/etc/dsynth/dsynth.ini` and the env-specific dsynth make config,
9. mark the environment ready,
10. run `compose` with `--oracle-profile off` and `--lock-root /work/DPorts`,
11. record the initial compose result separately from environment readiness,
12. drop you into a shell if `--shell` was requested and the environment is ready.

If initial compose fails, the command returns non-zero but the environment remains
`ready` for inspection and shell entry.

FreeBSD ports starts at the tip of the target's branch. `--freebsd-ref COMMIT`
starts it at that commit of the branch instead, for instance the one another
builder's env is on (`dev-env list` shows each env's). A commit that is not on
the branch is refused before anything is created.

### Which world

A chroot runs on the host's kernel, and a kernel runs an older world but not a
newer one. So by default an env gets the newest world of the host's own
version, as `uname -r` gives it: 6.6 on `6.6-RELEASE`, 6.7 on
`6.7-DEVELOPMENT`. When Avalon lists no world of that version, the newest of
an older version is used, and the create or rebase says so. Today that is the
case on a release: Avalon publishes dev worlds (`DEV`) only, so a 6.6 host
gets the last 6.5-DEV world. Release worlds (`REL`) are picked up the same way
once Avalon publishes them. The match is by version only: on a dev host the
newest world of its version can be a few days newer than its kernel.

`dev_env.world` in `polytropos.toml` changes the rule:

```toml
[dev_env]
world = "host"      # the default
# world = "latest"  # the newest world listed, whatever the host runs
# world = "6.7"     # the newest world of that version
```

`--asset NAME`, on `create` and on `rebase`, takes one named world for that
command instead. Worlds are ordered by version, then build date, then the
number of commits in the name, so a point release of an old version built
today does not count as newer than the dev branch. A name not in the usual
form is never chosen this way, but `--asset` still takes it. `create` prints
the world and why under step 1, `rebase` before it starts (and under `why` in
a dry run). A world that cannot be chosen, or an `--asset` neither cached nor
on Avalon, is refused before anything is created.

## Enter Later

```bash
sudo bin/dportsv3 dev-env shell 2026Q2-editors_vim
```

## Sync Dirty Host Edits

```bash
sudo bin/dportsv3 dev-env sync-dirty 2026Q2-editors_vim
```

This refreshes the env's ports checkout (`/work/ports-main`) from the original
host checkout,
then applies the host repo's current unstaged tracked changes and untracked files.

It covers the ports tree only. Uncommitted edits to the tool itself do not
reach a running env — recreate the env to pick those up.
Touched origins under `ports/<category>/<port>/...` are recorded in:

```text
/work/.dports-dev-touched-origins
```

## Update

```bash
sudo bin/dportsv3 dev-env update 2026Q4
```

This fast-forwards the env's DeltaPorts (`/work/ports-main`) and polytropos
checkouts from the host checkouts the env was created from; pull those first.
`--only DeltaPorts` or `--only polytropos` narrows it to one.

FreeBSD ports does not move. A bump of the upstream tree can rebuild much of
what the env builds, so `update` only fetches it and says where the env was
left and how far behind its branch that is:

```text
INFO:   freebsd-ports: left at 3f1c0a9d2b7e (branch 2026Q4), 212 commit(s) behind; --freebsd-ref to move it
```

`dev-env status` reports the same per checkout (`behind`, and `fetched_at`,
since the count is only as fresh as the last fetch), and `dev-env list` shows
each env's FreeBSD commit and count.

Moving it is a decision of its own:

```bash
sudo bin/dportsv3 dev-env update --freebsd-ref tip --dry-run 2026Q4   # what the move would bring
sudo bin/dportsv3 dev-env update --freebsd-ref tip 2026Q4             # the branch tip
sudo bin/dportsv3 dev-env update --freebsd-ref 1a2b3c4d5e6f 2026Q4    # a commit, forwards or back
```

The commit must be on the env's branch, and the branch stays checked out,
which compose requires. The move is refused, leaving freebsd-ports where it
was, while a job, a dsynth run or any other process (an open `shell` too) is
using the env, and when the checkout has uncommitted changes or commits of its
own. `--force` overrides those last two: uncommitted changes survive unless the
move changes the same file, in which case it is still refused, and the
commits stay in the reflog.
`--dry-run` counts the commits and the ports touched, says whether `Mk/`
changed (which reaches every port), and lists the touched ports DeltaPorts
overlays; it cannot count the rebuild, which dsynth decides. The composed tree
stays on the old commit until the next full compose (`regen`).

Overlays are written against whatever FreeBSD tree the DeltaPorts side builds
with, so an env held far behind composes overlays meant for a newer upstream.
Move envs deliberately, and keep the ones that build the same DeltaPorts
branch on the same commit.

## Destroy

```bash
sudo bin/dportsv3 dev-env destroy 2026Q2-editors_vim
```

`destroy` prompts for confirmation. Use `--yes` for batch or non-interactive runs:

```bash
sudo bin/dportsv3 dev-env destroy --yes 2026Q2-editors_vim
```

The env's [package generations](#package-generations) go with it. `destroy`
lists them first, and with `--yes` it refuses while one of them is served. An
env with its packages [in another directory](#packages-in-another-directory)
is different: they stay, generations included.

## Rebase

An env keeps the DragonFly world it was created on. `rebase` moves it to
another one without a destroy:

```bash
sudo bin/dportsv3 dev-env rebase --dry-run 2026Q4   # what would happen, changes nothing
sudo bin/dportsv3 dev-env rebase 2026Q4             # the world dev_env.world chooses
sudo bin/dportsv3 dev-env rebase --asset DragonFly-x86_64-20261023-DEV-v6.5.0-2121-gf25f77d1f4.world.tar.gz 2026Q4
```

Only the read-only base under `root/` changes. Everything in `writable/`
stays: the checkouts, dsynth's packages, logs and ccache, `/root`, `/tmp`,
`/construction` and the hooks in `/etc/dsynth`. The generator venv is
replaced, because it links the base's Python. dsynth rebuilds its Template
by itself when the world changes. Packages built on the old world stay where
they are (`dev-env path <env> --packages`); clear them yourself after a big
jump. To be able to go back to them, keep a
[generation](#package-generations) first.

The env has to be unmounted in between, so `rebase` refuses, changing
nothing, while anything holds it:

* a job: `/work/DeltaPorts` points at a job worktree instead of `ports-main`.
  Stop the runner, or point it at another env, before rebasing one it uses.
* dsynth worker mounts under `/work/dsynth/build`.
* a process inside the env, such as an open `shell` (found with `fstat`).
* a mount the dev-env did not make, such as a hand-mounted ccache directory.
  The rebase would take it down and not put it back, so unmount it first and
  mount it again afterwards.

The new base is provisioned while the env stays usable; the env is unmounted
only after that. A downloaded world that does not match the checksum Avalon
publishes for it is moved to `bases/archives/<asset>.bad`, and the rebase
stops. During the swap the env's status is `rebasing`, and `shell`,
`exec`, `sync-dirty` and `cleanup-mounts` refuse it. If a rebase is
interrupted, the env stays `rebasing`: run the same `rebase` again to resume,
or `destroy` it.

A plain `rebase` follows `dev_env.world` like `create` does, so an env on a
world newer than its host's version, put there with `--asset` or another
setting, moves back to the host's version on the next plain `rebase`, with a
warning that the target is older. Set `dev_env.world` to keep it where it is.

To go back, rebase with `--asset` and the old world's name (printed at the
end of a rebase). That reuses the old base only while the base inputs
(package lists, runtime profile, pkg options, pkg repositories, helper
scripts) are unchanged,
and only while the old archive is still in `bases/archives` or on Avalon,
which keeps about two months of worlds. When the old base was provisioned
with another runtime profile than the default, the end of the rebase says
so: set `DPORTS_DEV_RUNTIME_PROFILE` to that profile to reuse the base.

## Package Generations

dsynth builds into one directory, and a bad build replaces what was there. To
keep a set of packages, go back to one, or serve one while the next is being
built:

```bash
sudo bin/dportsv3 dev-env packages-snapshot 2026Q4 good       # keep the packages as "good"
sudo bin/dportsv3 dev-env packages-publish 2026Q4 good        # serve that copy
sudo bin/dportsv3 dev-env packages-restore 2026Q4 good broken # back to "good"; keep the current ones as "broken"
sudo bin/dportsv3 dev-env packages-list 2026Q4
```

A name left out is the date and time. `--dry-run` makes every check, says what
would be done and changes nothing.

Everything is in the env's `writable/work/dsynth/`, or in its
[own directory](#packages-in-another-directory) elsewhere:

- `packages/`: where dsynth builds
- `gens/<name>/`: a generation, a frozen copy. The packages are hard links, so
  a copy takes little space until the two differ, and building in `packages/`
  does not change it. Only the catalogue files are real copies.
- `gens/served`: a link to the generation chosen with `packages-publish`

Point a web server at `gens/served`, once, and never at `packages/`, which
changes during a build. `packages-publish` moves the link in one step, so a
client sees the old set or the new one. The server's user has to be able to
read it: the default cache root is below `/root`, which others usually cannot
enter. Leave `packages/` a real directory. When it is a link, `pkg repo` finds
no packages in it and the catalogue goes stale.

`packages-snapshot` and `packages-restore` refuse while a dsynth runs in the
env or a job holds it. A restore also refuses while the packages are mounted
anywhere else, as a crashed dsynth leaves them in its slots: `dsynth cleanup`
in the env unmounts those. Snapshot and publish also refuse a set whose catalogue
pkg could not use: `packagesite.pkg` is missing, or a failed `pkg repo` left
`packagesite.yaml` or `data` behind. `dsynth rebuild-repository` makes a new
one, but only after dsynth has built something in the env: it runs the pkg of
its own Template. Before that it prints "Rebuild failed", and still exits 0;
use `pkg repo /work/dsynth/packages` in the env instead.

A shell that is inside `packages/` during a restore stays in the old
directory, now `gens/<keep>`. Leave the directory and enter it again before
writing anything there. With the packages
[in another directory](#packages-in-another-directory), the restore refuses
instead and names the process.

To remove a generation, delete its directory: `rm -rf gens/<name>`. If it is
the one being served, publish another first. A generation also works as a
`file://` repository for provisioning (see
[pkg repositories](#pkg-repositories)), and unlike `packages/` it does not
change meanwhile.

## Packages In Another Directory

By default an env's packages are inside the env. To keep them somewhere else
on the host, on another disk or where a web server can read them, set this in
`polytropos.toml` before `create`:

```toml
[dev_env]
packages_dir = "/bigdisk/packages"
```

An env created with it has its packages in `/bigdisk/packages/<env>/packages`
and its [generations](#package-generations) in `/bigdisk/packages/<env>/gens`.
Inside the env nothing changes: the packages are mounted at
`/work/dsynth/packages`. Logs, options, build files and ccache stay in the
env. `dev-env path <env> --packages` prints the directory, wherever it is.

- The directory has to be absolute, and outside `envs_dir`.
- An env keeps the directory it was created with (`packages_dir` in its
  `env.json`). Changing the setting changes only envs created afterwards, and
  an env created without it keeps its packages inside until you
  [point it elsewhere](#an-env-that-already-exists).
- `destroy` leaves `<packages_dir>/<env>` alone and prints where it is. An
  env created later with the same name uses the packages it finds there, and
  says so. Remove the directory yourself when you no longer want them.
- When the directory is missing, for example because its disk is not mounted,
  every command that enters the env refuses, and so does `rebase`. An empty
  one in its place would make dsynth build everything again.
- `packages-restore` has to unmount the packages for a moment, so it refuses
  while a process is inside `/work/dsynth/packages`.

### An Env That Already Exists

Point it at a directory by hand, with nothing running in the env:

1. Make the directory, with a `packages` directory in it:
   `mkdir -p /bigdisk/packages/2026Q4/packages`. Move the env's packages
   there, or leave it empty and let dsynth build them again.
2. Set `"packages_dir": "/bigdisk/packages/2026Q4"` in the env's `env.json`
   (`dev-env path <env>` prints where that is). An older env has no such
   line; add it.
3. Enter the env. The directory is mounted from then on.

What is left in `writable/work/dsynth/packages` is hidden by the mount but
still takes space, so remove it before step 3. To change from one directory
to another, unmount `<env>/root/work/dsynth/packages` as well before entering
the env; it refuses otherwise.

## List

```bash
sudo bin/dportsv3 dev-env list
```

`list` also shows partial or still-creating environments left by interrupted
creation so they can be destroyed explicitly.

## Cleanup Mounts

```bash
sudo bin/dportsv3 dev-env cleanup-mounts --yes
```

This previews stale dports-dev mounts under the cache root and requires `--yes`
before unmounting them. If a mount target path was already removed by an
interrupted run, DragonFly may require a reboot to clear the orphaned mount.

## Default Layout

By default the helper stores state under `~/.cache/dports-dev/`:

- `bases/archives/`: downloaded Avalon archives
- `bases/provisioned/`: reusable DragonFly roots with `pkg`, tools, Python, and
  optional helper packages already installed
- `repos/deltaports.git/`: cached DeltaPorts mirror
- `repos/polytropos.git/`: cached mirror of this tool's checkout
- `repos/freebsd-ports.git/`: persistent git mirror
- `repos/dports.git/`: persistent DPorts mirror
- `venvs/generator/`: DragonFly-native cached generator virtualenvs
- `envs/<name>/root/`: chroot mount point for the read-only provisioned base
- `envs/<name>/writable/`: per-env writable trees mounted over `/work`,
  `/root`, `/tmp`, `/var/tmp`, `/etc/dsynth`, and `/construction`

`dev_env.packages_dir` puts the packages of new envs
[outside](#packages-in-another-directory) `envs/`.

The provisioned base cache is keyed by the Avalon world asset, the configured
tool package lists, the pkg options and pkg repositories when any are set, and
the selected runtime profile from
`dev-env/dports_dev_env/runtime-profiles.toml`. That manifest sits inside the
package rather than beside it because the generator reads the same manifest —
the agent's `python_runtime` health check falls back to it for a base that
does not record its profile — and can only reach it through the installed
package. Fresh envs mount this provisioned root read-only and layer small
writable per-env directories over the paths that need mutation, avoiding both
repeated `pkg-bootstrap` work and full root copies.

Runtime profiles declare the DragonFly packages required by the repo tooling
inside the chroot. The default profile is installed automatically during
provisioning, and provisioning stops if the base's `python3` is not the
profile's Python. When the ports tree moves its default Python (DPorts 2026Q4
went to 3.12, and `dportsv3-py312` became the default), add a profile, make it
the default, and rebase the environments; the changed profile data naturally
creates a distinct provisioned base. Until they are rebased, existing envs keep
working: each base records the profile it was provisioned with, the agent's
`python_runtime` check reads that record, and `bin/dportsv3` checks the profile
that matches the interpreter it runs. So keep the old profile until no env or
host uses it.

### pkg options

Provisioning runs `pkg-static` with fixed arguments: `bootstrap -yf`,
`update -f`, `install -y …` and `clean -ay`. To give pkg configuration
options, for instance when the world archive and the package repository
disagree about the OS version, list them in the `[dev_env]` section of
`polytropos.toml`, without the `-o`:

```toml
[dev_env]
pkg_options = ["IGNORE_OSVERSION=yes"]
```

Each entry becomes `-o KEY=VALUE` in front of the subcommand of every pkg call
that builds a base, and the run log names them when provisioning starts. A
world comes without pkg, so the first step is `make pkg-bootstrap` in `/usr`,
which fetches a bootstrap `pkg-static` and runs it from `/usr/Makefile`, where
no `-o` can be added. It gets the options as environment variables instead,
which pkg reads the same way but only under the name in capitals. So write
`KEY` in capitals, as `pkg.conf` spells it; an entry that is not `KEY=VALUE`
that way stops the command before anything runs.

A failing `pkg update` is a warning that names the options; the required
package installs that follow still stop provisioning when pkg cannot work.

The options are a base input: setting or changing them provisions a new base
on the next `create` or `rebase`, while bases built with none keep their ids.
They apply to provisioning only. pkg run later inside an env, by hand or for an
install hint, does not get them; pass `-o` yourself there.

### pkg repositories

Provisioning installs a base's packages from the repository in pkg's stock
configuration, Avalon. To use others as well, for packages Avalon does not
have yet, a port you fixed, or another builder's packages, name them in the
`[dev_env]` section:

```toml
[dev_env]
pkg_repositories = { local = { url = "file:///path/on/this/host" }, Avalon = { priority = 10 } }
```

Each entry is a pkg repository, with the keys `pkg.conf` gives one: `url`,
`priority`, `enabled`, `signature_type` and the rest. An entry without a `url`
changes a repository pkg already has; one that leaves out `priority` has
priority 0. Paths in `pubkey` and `fingerprints` are paths inside the base.
Instead of the inline form you can write one
`[dev_env.pkg_repositories.local]` section per repository, but only below the
last key of `[dev_env]`: a key written after such a section belongs to it.

polytropos builds none of these packages. It uses what the repositories hold:

- `file://` names a directory on the host. It is mounted in the base,
  read-only, while the base is provisioned. It needs a catalogue
  (`packagesite.pkg`), which `dsynth rebuild-repository` or `pkg repo <dir>`
  makes; `dsynth build` alone may leave none. `dev-env path <env> --packages`
  prints the directory of an env's own packages.
- Any other url, such as another builder's `https://` one, goes to pkg as
  written, `${ABI}` included.

pkg's own rules decide which repository a package comes from:

- A package provisioning names comes from the repository with the highest
  priority that has it. 0 is the lowest, and it is what Avalon has.
- A dependency that is not installed yet comes from whichever repository has
  the newest version. Between equal versions the priority usually decides, but
  not always: pkg can also take the one from a repository ranked lower. Python
  is such a dependency: git needs it, so it is there before provisioning names
  it.
- pkg itself is upgraded to the newest version in any repository.

So a repository ranked below Avalon can still provide more than what Avalon
lacks. The run says how many packages came from each repository you added, and
the log names them. In an env, `pkg-static query -a '%n-%v %R'` shows it for
every package.

`create` and `rebase` refuse a `file://` directory that is missing or has no
catalogue before they change anything. Provisioning stops when pkg cannot read
one of the repositories, because pkg then installs nothing at all. Packages of
another ABI in the directory cause that too: a rebase to a new ABI leaves the
old ones there, so clear them first. The setting applies to every base made on
the host, so before making a base of another ABI, turn the repository off with
`enabled = false`.

The repositories are a base input, and so is what each `file://` directory
holds. To put a fixed port into a base:

1. Build it in an env with dsynth, and run `dsynth rebuild-repository` there.
2. Name that env's package directory in `pkg_repositories`, with a higher
   priority than Avalon.
3. Rebase. The world is the same, but the catalogue changed, so the base is
   provisioned again.

Everything else provisioning names that is in that directory is used as well.
To use the fixed package alone, copy it to a directory of its own and run
`pkg repo` there. While a base is provisioned, nothing should write to a
`file://` directory it uses, dsynth included: if the catalogue changes
meanwhile, provisioning stops with an error instead of keeping the base.

A remote repository's updates do not ask for a new base, as Avalon's do not.
And this does not make provisioning work offline: `make pkg-bootstrap` always
downloads its `pkg-static`.

### Building for a new ABI

To build the packages for a new ABI from a dev-env, the env runs on a world of
that ABI before any packages exist for it, and takes its tools from the
previous ABI. A 6.7-DEV world asks for `dragonfly:6.8`, which the mirror has no
packages for until they are built. Without help, provisioning such a world
stops at `make pkg-bootstrap`, and the error points here. On a host older
than 6.7, also set `dev_env.world = "6.7"` (or `"latest"`), since by default
the host's own version is chosen. Then:

```toml
[dev_env]
pkg_options = ["ABI=dragonfly:6.6:x86:64"]
```

The env then builds packages of the new ABI, and those can replace the
borrowed ones:

1. Build the ports the base is made of, with dsynth, in the env. The base's
   own package database lists them, with their flavors:

   ```sh
   pkg-static query -a '%n %o %At %Av' | awk '{ o[$1] = $2 }
       $3 == "flavor" { f[$1] = "@" $4 }
       END { for (n in o) print o[n] f[n] }' | sort
   ```

2. Run `dsynth rebuild-repository`.
3. Remove the `ABI` option, and name the env's package directory in
   `pkg_repositories` (above). If Avalon has no set for the new ABI at all,
   add `Avalon = { enabled = false }`: pkg installs nothing while it cannot
   read a repository.
4. Rebase the env.

The dynamic `pkg` cannot load in such an env. It links the world's private
LibreSSL, and the 6.6 `pkg` wants `libprivate_ssl.so.53` where the 6.7-DEV
world ships `.so.60`. Nothing else the env installs uses those libraries. So
everything that runs pkg in an env runs `pkg-static`, which is the same program
statically linked: provisioning, `bin/dportsv3`'s check of the runtime profile,
and the agent's `python_runtime` health check. In the env's shell, type
`pkg-static` where you would type `pkg`, except to make a catalogue:
`pkg-static repo <dir>` fails, because zstd, the default compression, is not
built into it. Use `dsynth rebuild-repository`, or
`pkg-static repo -m <file> <dir>` with a meta file that sets
`packing_format = "txz"`.

dsynth builds its own pkg from the ports tree, but it reads the packages it
already has with the env's dynamic one. In such an env that fails, so a second
run builds again what the first one built, and `dsynth everything` deletes it.
Build in one run, and do not use `dsynth everything` there.

The generator virtualenv cache is keyed by what the venv is built from, not by
the provisioned base:

- the chroot's interpreter (its version and path): the venv's `bin/python` is
  a symlink to it;
- every distribution that interpreter can import, by name and version:
  `bin/dportsv3` creates the venv with `--system-site-packages`, so these are
  on its path and pip resolved against them;
- both `pyproject.toml` files in the tool checkout, the generator's and
  `dev-env/`'s, because `bin/dportsv3` installs dev-env into that same venv;
- the dev-env sources, hashed exactly as `bin/dportsv3` hashes them for its
  install stamp. The wrapper reinstalls a venv whose stamp does not match, so
  a key that left them out restored a venv only to have it reinstalled.

A new world or a helper-script change gives a new base but, with the same
Python and packages, the same venv. Each entry's `metadata.json` records
these inputs and the bases it has served. The venv lives at
`/work/polytropos/.venv` and is restored into fresh envs before the initial
compose, avoiding repeated `pip install -e` work, which needs PyPI, while
still letting the editable install use the env-local sources.

Default shared distfiles mount:

- host: `/usr/distfiles`
- env: `/usr/distfiles`

Override with `DPORTS_DEV_HOST_DISTDIR` or set it to an empty value to disable
the mount.

## Inside The Env

Two source trees, and the difference between them matters:

- `/work/DeltaPorts` — the ports tree. This is the edit surface: patches,
  overlays and `ports/<category>/<port>/` live here, and it is the only prefix
  the agentic repair loop is permitted to write to. The path is fixed. It is
  written into the LLM prompt text and enforced by the worker guardrails, which
  reject writes anywhere else, so it did not move when the tool was split out
  into its own repository and will not move for the package rename either.

  It is a *relative symlink*, not a directory. It points at `ports-main` when
  no build job is running, and at that job's own worktree while one is. Keeping
  the name fixed while swapping what it points at is what lets each build get
  an isolated tree without the agent, the guardrails or the prompts learning a
  second name for the ports tree. The target must stay relative: the same link
  is followed from inside the chroot (`/work/...`) and from the host's writable
  layer, and an absolute target resolves under only one of those.
- `/work/ports-main` — the real ports checkout. This is what dev-env clones,
  fetches and syncs, and it owns the git object store that every job worktree
  branches from. Plumbing names this path; agent-facing code never does.
- `/work/job-<kind>-<id>` — one build job's worktree, created at job start and
  destroyed at job end. Nothing is scrubbed afterwards because nothing the job
  dirtied outlives it.

  Host-side code may *read and write files* through the symlink, but must not
  run git through it: a linked worktree's `gitdir:` pointer is absolute and
  chroot-shaped, so git only resolves from inside the chroot.
- `/work/polytropos` — this tool. The wrapper is `/work/polytropos/bin/dportsv3`
  and the generator venv sits at `/work/polytropos/.venv`. Before the split the
  tool shipped as a subdirectory of the ports checkout and had no path of its
  own.

Alongside them: `/work/freebsd-ports`, `/work/DPorts` (the lock root),
`/work/artifacts/compose/<target>` (composed output) and `/work/dsynth/`.

`showenv` prints these as `DELTAPORTS_ROOT`, `POLYTROPOS_ROOT`,
`FREEBSD_PORTS_ROOT` and `DPORTS_LOCK_ROOT`.

## In-Chroot Helpers

The shell defines:

- `regen`: rerun compose for the environment target
- `reapply`: rerun targeted compose for explicit origins, touched origins from
  `sync-dirty`, or the selected env origin
- `dbuild`: run `dsynth -p "$DPORTS_DSYNTH_PROFILE" build` for the selected origin, or for
  origins passed as arguments
- `showenv`: print `DPORTS_*` environment variables

The generated dsynth profile is the environment name, exposed as
`DPORTS_DSYNTH_PROFILE`, and uses:

- ports tree: `/work/artifacts/compose/<target>`
- packages: `/work/dsynth/packages`
- repository: `/work/dsynth/packages/All`
- build root: `/work/dsynth/build`
- logs: `/work/dsynth/logs`
- options: `/work/dsynth/options`
- distfiles: `/usr/distfiles`

## Notes

- `compose` failures do not delete the environment; the root is kept for manual
  inspection.
- The helper preserves DragonFly immutable flags during extraction and env
  creation, and only clears them during cleanup so environments can still be
  removed reliably.
- Tool bootstrapping is best-effort beyond the required package list. The exact
  package name providing `genpatch` may need adjustment for your host package
  repositories.
- The helper is intentionally structured around a `BACKEND` field in state so a
  future jail backend can reuse the same UX.
