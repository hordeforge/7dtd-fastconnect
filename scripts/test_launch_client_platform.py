#!/usr/bin/env python3
"""Offline gate for launch_client.sh plumbing.

Runs the launcher against a fake game dir + stub Proton/steam/pactl so each
gate exercises real script behavior without a game install:

- CLIENT_PLATFORM=local swap/restore: platform.cfg must be swapped to Local
  before launch and restored afterwards (the trap), without touching the real
  install. Matching is case-insensitive (1/local/lan); an unrecognized value
  warns and is ignored rather than silently launching with Steam auth.
- 7DTD_CONNECT forwarding: -connect= must reach the game process argv (the
  mod's core join path), and the EAC-off/render flags are part of the
  launcher's contract with the game (any C# client mod requires EAC off).
- COMPAT derivation: a GAME outside the default Steam root must derive its
  Proton prefix from GAME's own library; losing that silently falls through
  to the steam -applaunch branch, which loses environment passthrough.
- Steam fallback: no usable Proton still forwards -connect= and exports
  7DTD_CONNECT to the steam process.
- Client mute: default-on mutes matching sink inputs through the launched
  helper (stub pactl); CLIENT_MUTE=0 never invokes pactl.
- GFX_API: the chosen forced render backend reaches the game exactly once,
  none forces no backend, and an invalid value aborts before any launch.

The stub Proton execs its args into a stub game exe that records its argv,
so tests assert what actually reaches the game process.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest


def _repo_root() -> Path:
    """Walk up to the directory holding the project marker.

    Counting parent hops instead breaks silently the moment this file moves a
    level, and the failure looks like a missing launcher rather than a bad path.
    """
    marker = "pyproject.toml"
    here = Path(__file__).resolve()
    for candidate in here.parents:
        if (candidate / marker).is_file():
            return candidate
    missing = f"no {marker} above {here}"
    raise RuntimeError(missing)


ROOT = _repo_root()
LAUNCH = ROOT / "scripts" / "launch_client.sh"
STEAM_CFG = "platform=Steam\ncrossplatform=EOS\nserverplatforms=Steam,XBL,PSN,LAN,\n"
LOCAL_CFG = "platform=Local\ncrossplatform=None\nserverplatforms=Steam,LAN,Local,\n"
# The launcher forwards SIGTERM to `exit 143`, so the trap-driven cleanup path
# is observable as exactly this status.
TERM_EXIT_STATUS = 128 + int(signal.SIGTERM)

# How long a launcher may take to return in the stubborn-poller test. Its
# game stub runs 2s and the reap grace is 1s, so anything near the stub
# helper's 120s sleep means the exit path waited for the poller after all.
LAUNCH_EXIT_BOUND_SEC = 30

# Vars launch_client.sh reads; scrub them so a developer shell that happens to
# carry 7DTD_CONNECT / CLIENT_* cannot change what these tests exercise.
SCRUB = {
    "GAME",
    "PROTON",
    "COMPAT",
    "STEAM_APPID",
    "STEAM_ROOT",
    "7DTD_CONNECT",
    "CLIENT_MUTE",
    "SEVEN_DAYS_TO_DIE_CLIENT_MUTE",
    "CLIENT_MUTE_TIMEOUT",
    "SEVEN_DAYS_TO_DIE_CLIENT_MUTE_TIMEOUT",
    "CLIENT_PLATFORM",
    "STEAM_COMPAT_CLIENT_INSTALL_PATH",
    "GFX_API",
    "WINEDLLOVERRIDES",
}
# launch_client.sh rejects an unknown GFX_API with this usage-error status
# before any side effect (game run, platform.cfg swap).
GFX_API_EXIT_STATUS = 2
BASE_ENV = {k: v for k, v in os.environ.items() if k not in SCRUB}

# One matching stream (index 7) next to an unrelated one (index 9): the mute
# filter reached through the full launch path must mute the game stream only.
STREAMS_JSON = (
    '[{"index": 7, "properties": {"application.name": "7DaysToDie"}},\n'
    ' {"index": 9, "properties": {"application.name": "spotify"}}]\n'
)

# Shared pactl test double (same file the bash mute/unmute gates copy).
PACTL_STUB = ROOT / "scripts" / "testdata" / "pactl_stub.sh"


def stub_path(bin_dir: Path) -> str:
    """PATH where the stubs in bin_dir shadow the real tools by name.

    The host PATH stays behind them: the mute helper refuses every path when
    either pactl or jq is missing, so a PATH of only bin_dir would turn a
    "muted" assertion into a silent WARN on any machine whose jq lives
    outside the stub directory.
    """
    return str(bin_dir) + os.pathsep + BASE_ENV["PATH"]


STEAM_STUB = """printf '%s\\n' "$@" > "$STEAM_ARGV"
printenv 7DTD_CONNECT > "$STEAM_ENV_CONNECT"
"""

# Last-resort guard: any launch that reaches for the host's real `steam` would
# bootstrap a full Steam client into the fake HOME (gigabytes, minutes) before
# this suite could notice. The guard fails fast instead; tests that exercise
# the fallback put their own recording stub earlier on PATH.
STEAM_GUARD_EXIT_STATUS = 99
STEAM_GUARD_STUB = f"""echo \"guard: unexpected host steam launch: $*\" >&2
exit {STEAM_GUARD_EXIT_STATUS}
"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env bash\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _setup(
    tmp_path: Path,
    *,
    game_dir: Path | None = None,
    game_run_seconds: float = 0,
) -> Path:
    """Fake install: game dir + platform.cfg + exe stub recording its argv."""
    game = game_dir if game_dir is not None else tmp_path / "game"
    game.mkdir(parents=True, exist_ok=True)
    (game / "platform.cfg").write_text(STEAM_CFG, encoding="utf-8")
    record = tmp_path / "game-argv.txt"
    # Proton runs the exe with cwd=game and passes extra args through. The
    # optional sleep keeps the launcher alive long enough that backgrounded
    # children (the mute poller) finish their first poll deterministically.
    # The cfg snapshot is the only way to observe the swap itself: the file on
    # disk after the launcher exits is back to the pre-swap Steam config
    # either way, so a launcher that never swapped at all still looks correct.
    body = (
        f"if [[ -f platform.cfg ]]; then "
        f"cp platform.cfg {shlex.quote(str(tmp_path / 'platform-at-launch.txt'))}; fi\n"
    )
    body += f"printf '%s\\n' \"$@\" > {shlex.quote(str(record))}\n"
    if game_run_seconds > 0:
        # The launcher invokes ./7DaysToDie.exe relative to cwd=game, so no
        # absolute-path pgrep can see the stub; it records its own pid instead.
        # $$ is stable here: every exec from the launcher's env job through
        # proton-stub down to this script keeps the same pid.
        pidfile = tmp_path / "game-pid.txt"
        body += f"echo $$ > {shlex.quote(str(pidfile))}\nsleep {game_run_seconds}\n"
    _write_executable(game / "7DaysToDie.exe", body)
    _write_executable(tmp_path / "proton-stub", 'shift\nexec "$@"\n')
    return game


def _launch_env(
    tmp_path: Path,
    *,
    local_platform: bool = True,
    connect: str | None = None,
    mute: bool = False,
    extra_env: dict[str, str | None] | None = None,
) -> dict[str, str]:
    """Build the sandboxed env for a launcher run; see _launch."""
    env = {
        **BASE_ENV,
        "GAME": str(tmp_path / "game"),
        "HOME": str(tmp_path / "home"),
    }
    # mute=False pins CLIENT_MUTE=0 so tests stay quiet; mute=True leaves the
    # variable unset so the launcher's default-on behavior is what runs.
    if not mute:
        env["CLIENT_MUTE"] = "0"
    if local_platform:
        env["CLIENT_PLATFORM"] = "local"
    if connect is not None:
        env["7DTD_CONNECT"] = connect
    # Default to the direct-Proton branch unless the test pins PROTON itself
    # (usually to None): the launcher only reaches the steam -applaunch
    # fallback when no Proton is found, and with HOME redirected that fallback
    # would exec the host's real steam client.
    if extra_env is None or "PROTON" not in extra_env:
        env.setdefault("PROTON", str(tmp_path / "proton-stub"))
        compat = tmp_path / "compat"
        compat.mkdir(exist_ok=True)
        env.setdefault("COMPAT", str(compat))
    if extra_env is not None:
        for key, value in extra_env.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    guard_bin = tmp_path / "guard-bin"
    guard_bin.mkdir(exist_ok=True)
    _write_executable(guard_bin / "steam", STEAM_GUARD_STUB)
    # PATH is rebuilt, not extended: a test's stub dir first, then the guard,
    # then the host PATH. Extending the inherited PATH would leave the system
    # dirs (and the real steam) ahead of the guard, making it dead weight.
    stub_dirs = (extra_env or {}).get("PATH") or ""
    parts = [stub_dirs, str(guard_bin), BASE_ENV.get("PATH", "")]
    env["PATH"] = os.pathsep.join(p for p in parts if p)
    return env


def _launch(
    tmp_path: Path,
    *,
    local_platform: bool = True,
    connect: str | None = None,
    mute: bool = False,
    extra_env: dict[str, str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the launcher sandboxed; a None extra_env value omits the variable
    entirely (e.g. PROTON unset selects the steam -applaunch fallback or
    COMPAT derivation from GAME's library)."""
    return subprocess.run(
        ["bash", str(LAUNCH)],
        env=_launch_env(
            tmp_path,
            local_platform=local_platform,
            connect=connect,
            mute=mute,
            extra_env=extra_env,
        ),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _argv(tmp_path: Path) -> list[str]:
    record = tmp_path / "game-argv.txt"
    assert record.exists(), "stub game exe was never invoked"
    return record.read_text(encoding="utf-8").splitlines()


def _platform_at_launch(tmp_path: Path) -> str:
    """platform.cfg as the game process itself saw it: the Local swap is
    observable only in-window, never in the file left behind after exit."""
    snap = tmp_path / "platform-at-launch.txt"
    assert snap.exists(), "stub game exe never saw a platform.cfg (no swap window observed)"
    return snap.read_text(encoding="utf-8")


def test_local_platform_swap_and_restore(tmp_path: Path) -> None:
    game = _setup(tmp_path)
    r = _launch(tmp_path)
    assert r.returncode == 0, r.stderr
    # The game ran against the swapped config, not the Steam one.
    assert _platform_at_launch(tmp_path) == LOCAL_CFG
    # Trap restored the original config.
    assert (game / "platform.cfg").read_text(encoding="utf-8") == STEAM_CFG
    # No leftover backup.
    assert not (game / "platform.cfg.re-localbak").exists()


def test_no_platform_override_leaves_config_alone(tmp_path: Path) -> None:
    game = _setup(tmp_path)
    r = _launch(tmp_path, local_platform=False)
    assert r.returncode == 0, r.stderr
    assert _platform_at_launch(tmp_path) == STEAM_CFG
    assert (game / "platform.cfg").read_text(encoding="utf-8") == STEAM_CFG


def test_invalid_platform_value_leaves_config_alone(tmp_path: Path) -> None:
    """Only 1/local/lan (any case) select Local; anything else must be ignored,
    but not silently: a typo'd value would otherwise launch with Steam auth and
    fail much later with opaque join errors."""
    game = _setup(tmp_path)
    r = _launch(tmp_path, local_platform=False, extra_env={"CLIENT_PLATFORM": "bogus"})
    assert r.returncode == 0, r.stderr
    assert "CLIENT_PLATFORM='bogus' is not 1/local/lan" in r.stderr
    assert _platform_at_launch(tmp_path) == STEAM_CFG
    assert (game / "platform.cfg").read_text(encoding="utf-8") == STEAM_CFG
    assert not (game / "platform.cfg.re-localbak").exists()


@pytest.mark.parametrize("value", ["LOCAL", "Lan", " local ", "1"])
def test_platform_value_matches_case_insensitively(
    tmp_path: Path,
    value: str,
) -> None:
    """Uppercase/padded aliases of the documented values select Local mode too;
    the swap must still restore (the value only changes matching, not the trap
    contract)."""
    game = _setup(tmp_path)
    r = _launch(tmp_path, extra_env={"CLIENT_PLATFORM": value})
    assert r.returncode == 0, r.stderr
    assert "WARN" not in r.stderr
    # Matching is the whole point of this case: an unmatched value would launch
    # with Steam auth, which the post-exit config cannot reveal.
    assert _platform_at_launch(tmp_path) == LOCAL_CFG
    assert (game / "platform.cfg").read_text(encoding="utf-8") == STEAM_CFG
    assert not (game / "platform.cfg.re-localbak").exists()


def test_empty_platform_value_is_unset_not_warning(tmp_path: Path) -> None:
    """Empty means unset (the repo-wide rule): no Local mode, no warning."""
    game = _setup(tmp_path)
    r = _launch(tmp_path, local_platform=False, extra_env={"CLIENT_PLATFORM": ""})
    assert r.returncode == 0, r.stderr
    assert "CLIENT_PLATFORM" not in r.stderr
    assert _platform_at_launch(tmp_path) == STEAM_CFG
    assert (game / "platform.cfg").read_text(encoding="utf-8") == STEAM_CFG


def test_leftover_backup_is_restored_then_reswapped(tmp_path: Path) -> None:
    """A hard-killed previous run leaves the cfg swapped + a backup; the next
    launch must restore it first, then swap fresh (self-healing)."""
    game = _setup(tmp_path)
    # Simulate the interrupted state: cfg swapped to Local + backup of Steam.
    (game / "platform.cfg").write_text(LOCAL_CFG, encoding="utf-8")
    (game / "platform.cfg.re-localbak").write_text(STEAM_CFG, encoding="utf-8")
    r = _launch(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "restored from a previous interrupted run" in r.stdout
    # Freshly swapped, not left on the interrupted run's Local config.
    assert _platform_at_launch(tmp_path) == LOCAL_CFG
    # After the clean exit the original Steam config is back.
    assert (game / "platform.cfg").read_text(encoding="utf-8") == STEAM_CFG


@pytest.mark.skipif(os.getuid() == 0, reason="root ignores dir permissions")
def test_failed_setup_restores_swapped_platform(tmp_path: Path) -> None:
    """A failure AFTER the Local-platform swap must still reach the exit traps.
    The traps used to be installed after swap_local_platform, so a set -e abort
    in between (here: mkdir -p of LOGDIR under a read-only COMPAT) left the
    game install swapped to the Local platform with no restore until the next
    launch self-healed it."""
    game = _setup(tmp_path)
    compat = tmp_path / "compat-ro"
    compat.mkdir()
    compat.chmod(0o500)  # -d passes; mkdir beneath fails for non-root
    try:
        r = _launch(tmp_path, extra_env={"COMPAT": str(compat)})
    finally:
        compat.chmod(0o700)
    assert r.returncode != 0, r.stdout + r.stderr
    assert (game / "platform.cfg").read_text(encoding="utf-8") == STEAM_CFG
    assert not (game / "platform.cfg.re-localbak").exists()


def _stub_game_pid(tmp_path: Path) -> int:
    """Pid of THIS test's running stub game exe, as recorded by the stub
    itself. A pgrep on <gamedir>/7DaysToDie.exe can never match because the
    launcher execs the exe by its relative form (cwd=game), and a bare exe-name
    match would see a real 7 Days To Die client running elsewhere on the host."""
    pidfile = tmp_path / "game-pid.txt"
    assert pidfile.exists(), "stub game exe was never invoked"
    return int(pidfile.read_text(encoding="utf-8").strip())


def _process_alive(pid: int) -> bool:
    """Non-zombie liveness. Zombie-aware so a container PID 1 that never reaps
    an orphaned stub cannot spin the wait out to its deadline."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    return not stat.rpartition(b") ")[2].startswith(b"Z")


def test_sigterm_runs_cleanup_traps(tmp_path: Path) -> None:
    """TERM must not kill the launcher dead where it stands: one_shot_join.sh
    stops launchers with TERM, so the exit traps have to run (restore
    platform.cfg) and the exit status must propagate as 143. The TERM is also
    forwarded to the waited game child: a launcher that exited while Proton
    kept running would orphan the wine stack."""
    game = _setup(tmp_path, game_run_seconds=30)
    env = _launch_env(tmp_path)
    # Pipes would be held open by the stub game if it outlived the launcher,
    # deadlocking communicate/wait; devnull avoids that. A new session keeps
    # the game subtree killable as a unit.
    proc = subprocess.Popen(
        ["bash", str(LAUNCH)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        # Wait until the stub game is actually up before signalling, so the
        # TERM forwarding below cannot race a not-yet-started GAME_PID into
        # being a silent no-op.
        deadline = time.monotonic() + 10
        while not (tmp_path / "game-pid.txt").exists():
            assert time.monotonic() < deadline, "stub game exe never started"
            assert proc.poll() is None, "launcher exited early"
            time.sleep(0.05)
        game_pid = _stub_game_pid(tmp_path)
        proc.terminate()
        proc.wait(timeout=15)
        assert proc.returncode == TERM_EXIT_STATUS, proc.returncode
        # The EXIT trap restored the original config.
        assert (game / "platform.cfg").read_text(encoding="utf-8") == STEAM_CFG
        assert not (game / "platform.cfg.re-localbak").exists()
        # The forwarded TERM took the stub game down with the launcher.
        deadline = time.monotonic() + 10
        while _process_alive(game_pid):
            assert time.monotonic() < deadline, "stub game survived launcher TERM"
            time.sleep(0.1)
    finally:
        # Belt and braces: reap anything left in the session (e.g. an orphaned
        # sleep grandchild of the stub) so nothing outlives the test.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


@pytest.mark.skipif(os.getuid() == 0, reason="root ignores dir permissions")
def test_concurrent_launcher_does_not_steal_the_platform_backup(tmp_path: Path) -> None:
    """Two launchers on one install must not share the single backup slot.

    The first swaps platform.cfg to Local and holds it for its whole run; a
    second launcher must neither back up that Local config nor restore it on
    its way out, or the player's Steam platform.cfg is destroyed for good.
    The second launcher aborts right after the swap decision (read-only log
    dir), which still exercises its exit trap.
    """
    game = _setup(tmp_path, game_run_seconds=60)
    first = subprocess.Popen(
        ["bash", str(LAUNCH)],
        env=_launch_env(tmp_path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        # The swap lands before the first launcher starts waiting on the game,
        # so waiting on it cannot race the launcher's own startup.
        deadline = time.monotonic() + 10
        while (game / "platform.cfg").read_text(encoding="utf-8") != LOCAL_CFG:
            assert time.monotonic() < deadline, "first launcher never swapped platform.cfg"
            assert first.poll() is None, "first launcher exited early"
            time.sleep(0.05)
        compat = tmp_path / "compat-ro"
        compat.mkdir()
        compat.chmod(0o500)  # -d passes; mkdir beneath fails for non-root
        try:
            second = _launch(tmp_path, extra_env={"COMPAT": str(compat)})
        finally:
            compat.chmod(0o700)
        assert second.returncode != 0, second.stdout + second.stderr
        assert "another launcher holds the swap" in second.stdout, second.stdout
        assert first.poll() is None, "first launcher died during the second run"
        # The live owner's swap and backup are untouched.
        assert (game / "platform.cfg").read_text(encoding="utf-8") == LOCAL_CFG
        assert (game / "platform.cfg.re-localbak").read_text(encoding="utf-8") == STEAM_CFG
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(first.pid, signal.SIGKILL)
        first.wait(timeout=15)
    # Hard-killed owner: the backup of the Steam config survives intact, which
    # is what the next launch self-heals from (see the leftover-backup test).
    assert (game / "platform.cfg.re-localbak").read_text(encoding="utf-8") == STEAM_CFG


@pytest.mark.skipif(shutil.which("flock") is None, reason="swap lock needs flock")
def test_swap_lock_does_not_outlive_the_launcher(tmp_path: Path) -> None:
    """A completed launcher must not leave the install locked.

    flock is held on the open file description, which a forked child shares
    and an exec'd one keeps, so anything the launcher starts that outlives it
    goes on holding the swap lock. That is the shape of the steam
    -applaunch fallback: `steam -applaunch` returns as soon as it has handed
    the game off, and the game keeps running for its own hours. The launcher
    restores platform.cfg and exits, the next launcher is then refused the
    install for the rest of that game's life even though no launcher holds
    the swap, and that refusal path skips the self-heal which would put the
    Steam config back.

    The stub stands in for steam: it leaves a long-lived grandchild holding
    the inherited descriptor and returns immediately, as the real launcher
    does.
    """
    game = _setup(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    outliver = tmp_path / "outliver.pid"
    _write_executable(
        bin_dir / "steam",
        # The outliver's streams are detached so it does not hold the
        # launcher's captured stdout pipe open: it must outlive the launcher
        # as a process, not as a reason for the caller to block on a read.
        f"sleep 120 </dev/null >/dev/null 2>&1 &\necho $! > {shlex.quote(str(outliver))}\nexit 0\n",
    )
    r = _launch(
        tmp_path,
        extra_env={"PATH": stub_path(bin_dir), "PROTON": None, "COMPAT": None},
    )
    assert r.returncode == 0, r.stderr
    outliver_pid = int(outliver.read_text(encoding="utf-8").strip())
    try:
        assert _process_alive(outliver_pid), "stub outliver died with the launcher"
        lock = game / "platform.cfg.re-local.lock"
        assert lock.exists(), "launcher took no platform lock to test"
        probe = subprocess.run(
            ["flock", "-n", str(lock), "true"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe.returncode == 0, (
            "platform lock still held after the launcher exited "
            f"(flock rc={probe.returncode}); a launched process inherited it"
        )
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(outliver_pid, signal.SIGKILL)


def _pgrep_pids(pattern: str) -> list[str]:
    out = subprocess.run(
        ["pgrep", "-f", pattern],
        capture_output=True,
        text=True,
        check=False,
    )
    return out.stdout.split()


def _mute_poller_pids(timeout_arg: str) -> list[str]:
    """PIDs of running mute_client_audio.sh pollers started with timeout_arg.
    Anchored to this repo's scripts dir so a poller from another checkout (or
    another developer's parallel run) cannot satisfy or poison the wait."""
    return _pgrep_pids(
        rf"{re.escape(str(ROOT / 'scripts'))}/mute_client_audio\.sh {re.escape(timeout_arg)}",
    )


def test_sigterm_does_not_orphan_mute_poller(tmp_path: Path) -> None:
    """The default launch (no platform swap) previously had no traps at all,
    so TERM killed the launcher outright and left the mute poller running its
    full window. TERM must now reap the poller via the shared exit path."""
    _setup(tmp_path, game_run_seconds=30)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # pactl lists no streams, jq prints nothing: the helper keeps polling
    # until its deadline, which is what the launcher must cut short.
    _write_executable(bin_dir / "pactl", "echo '[]'\n")
    _write_executable(bin_dir / "jq", "exit 0\n")
    env = _launch_env(
        tmp_path,
        local_platform=False,
        mute=True,
        extra_env={"PATH": stub_path(bin_dir), "CLIENT_MUTE_TIMEOUT": "300"},
    )
    proc = subprocess.Popen(
        ["bash", str(LAUNCH)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        # Wait until the poller is actually up before signalling, so the test
        # cannot race the launcher's own startup ordering.
        deadline = time.monotonic() + 10
        while not _mute_poller_pids("300"):
            assert time.monotonic() < deadline, "mute poller never started"
            assert proc.poll() is None, "launcher exited early"
            time.sleep(0.1)
        proc.terminate()
        proc.wait(timeout=15)
        assert proc.returncode == TERM_EXIT_STATUS, proc.returncode
        deadline = time.monotonic() + 10
        while _mute_poller_pids("300"):
            assert time.monotonic() < deadline, "mute poller survived TERM"
            time.sleep(0.1)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


def test_connect_env_forwards_connect_arg(tmp_path: Path) -> None:
    _setup(tmp_path)
    r = _launch(tmp_path, connect="127.0.0.1:27025")
    assert r.returncode == 0, r.stderr
    argv = _argv(tmp_path)
    assert "-connect=127.0.0.1:27025" in argv
    assert "-skipintro" in argv


def test_eac_off_and_render_flags_reach_game(tmp_path: Path) -> None:
    """EAC off is mandatory for any C# client mod (AGENTS.md rule 1); the
    render/log flags are the launcher's contract with the game process."""
    _setup(tmp_path)
    r = _launch(tmp_path)
    assert r.returncode == 0, r.stderr
    argv = _argv(tmp_path)
    assert "-noeac" in argv
    assert "-force-d3d11" in argv
    assert "-nogs" in argv
    assert "-logfile" in argv
    assert "-disablenativeinput" in argv


def test_proton_disables_xinput_dlls(tmp_path: Path) -> None:
    """On V3.2.0 InControl still called XInputGetState after -disablenativeinput
    (not re-probed on the V3.4.0 (b10) client); Proton's xinput1_3 crashes a
    Steam-free Local client unless those DLLs are disabled. Keep a
    caller-supplied WINEDLLOVERRIDES prefix."""
    _setup(tmp_path)
    record = tmp_path / "winedll.txt"
    _write_executable(
        tmp_path / "proton-stub",
        f'printenv WINEDLLOVERRIDES > {shlex.quote(str(record))}\nshift\nexec "$@"\n',
    )
    r = _launch(tmp_path, extra_env={"WINEDLLOVERRIDES": "existing.dll=n"})
    assert r.returncode == 0, r.stderr
    text = record.read_text(encoding="utf-8")
    assert "existing.dll=n" in text
    assert "xinput1_3.dll=d" in text
    assert "xinput1_4.dll=d" in text
    assert "xinput9_1_0.dll=d" in text


@pytest.mark.parametrize(
    "api,flag",
    [("d3d12", "-force-d3d12"), ("vulkan", "-force-vulkan"), ("glcore", "-force-glcore")],
)
def test_gfx_api_override_selects_single_backend(
    tmp_path: Path,
    api: str,
    flag: str,
) -> None:
    """GFX_API swaps the forced backend. Unity keeps only the first -force-*
    it sees, so the launcher must emit exactly one flag, from the chosen API."""
    _setup(tmp_path)
    r = _launch(tmp_path, extra_env={"GFX_API": api})
    assert r.returncode == 0, r.stderr
    forced = [a for a in _argv(tmp_path) if a.startswith("-force-")]
    assert forced == [flag]


def test_gfx_api_none_forces_no_backend(tmp_path: Path) -> None:
    """GFX_API=none lets the game choose its own backend."""
    _setup(tmp_path)
    r = _launch(tmp_path, extra_env={"GFX_API": "none"})
    assert r.returncode == 0, r.stderr
    assert not [a for a in _argv(tmp_path) if a.startswith("-force-")]


def test_invalid_gfx_api_aborts_before_launch(tmp_path: Path) -> None:
    """An unknown GFX_API is a usage error (exit 2) before any side effect:
    no game run, no platform.cfg swap."""
    game = _setup(tmp_path)
    r = _launch(tmp_path, extra_env={"GFX_API": "metal"})
    assert r.returncode == GFX_API_EXIT_STATUS, r.stdout + r.stderr
    assert "GFX_API must be d3d11, d3d12, vulkan, glcore or none" in r.stderr
    assert not (tmp_path / "game-argv.txt").exists()
    assert (game / "platform.cfg").read_text(encoding="utf-8") == STEAM_CFG


@pytest.mark.parametrize(
    "api,flag",
    [("Vulkan", "-force-vulkan"), (" vulkan ", "-force-vulkan"), ("NONE", "")],
)
def test_gfx_api_value_is_trimmed_and_case_folded(
    tmp_path: Path,
    api: str,
    flag: str,
) -> None:
    """Launcher enums all take the same shape: a value typed as VULKAN or
    ' vulkan ' is the documented value, not a usage error."""
    _setup(tmp_path)
    r = _launch(tmp_path, extra_env={"GFX_API": api})
    assert r.returncode == 0, r.stderr
    forced = [a for a in _argv(tmp_path) if a.startswith("-force-")]
    assert forced == ([flag] if flag else [])


def _launcher_copy_with_mute_helper(tmp_path: Path, helper_body: str) -> Path:
    """A private copy of scripts/ whose mute_client_audio.sh is `helper_body`.

    The launcher resolves its mute helper next to itself, so a stub can only
    be substituted through a copy of the tree. Copying keeps the real
    launcher, proton_paths.sh and log_sanitize.sh in the run: only the helper
    under test is replaced.
    """
    scripts = tmp_path / "scripts"
    shutil.copytree(ROOT / "scripts", scripts, ignore=shutil.ignore_patterns("__pycache__"))
    _write_executable(scripts / "mute_client_audio.sh", helper_body)
    return scripts / "launch_client.sh"


def test_stubborn_mute_poller_cannot_hang_the_exit_path(tmp_path: Path) -> None:
    """The reap of the mute poller runs on the launcher's own exit path, so a
    helper that does not answer TERM must not hold the launcher open: a bare
    wait has no timeout, and hanging there strands platform.cfg in the swapped
    Local state and never returns to whoever started the client.

    bash defers an ignored TERM until the foreground call it sits in returns,
    which is exactly what a helper blocked in a wedged pactl looks like, so the
    stub here reproduces that shape: a long sleep that TERM does not cut.
    """
    game = _setup(tmp_path, game_run_seconds=2)
    launcher = _launcher_copy_with_mute_helper(
        tmp_path,
        "trap '' TERM\nsleep 120\n",
    )
    env = _launch_env(
        tmp_path,
        mute=True,
        extra_env={"CLIENT_MUTE_TIMEOUT": "300", "MUTE_POLL_STOP_GRACE_SEC": "1"},
    )
    started = time.monotonic()
    proc = subprocess.Popen(
        ["bash", str(launcher)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        # The game stub exits after 2s; the launcher must follow promptly
        # instead of waiting out the helper's 120s sleep.
        stdout, stderr = proc.communicate(timeout=LAUNCH_EXIT_BOUND_SEC)
        elapsed = time.monotonic() - started
        assert proc.returncode == 0, stdout + stderr
        assert elapsed < LAUNCH_EXIT_BOUND_SEC, (
            f"launcher exit path hung {elapsed:.0f}s on the mute poller"
        )
        assert "mute helper ignored TERM for 1s; killing it" in stderr, stderr
        # The exit trap still ran to the end: platform.cfg is back to Steam.
        assert (game / "platform.cfg").read_text(encoding="utf-8") == STEAM_CFG
        assert not (game / "platform.cfg.re-localbak").exists()
        # The helper leads its own process group, so the call it was wedged in
        # dies with it: nothing of the poller is left polling pactl.
        assert not _pgrep_pids(re.escape(str(launcher.parent / "mute_client_audio.sh")))
    finally:
        with contextlib.suppress(ProcessLookupError, subprocess.TimeoutExpired):
            os.killpg(proc.pid, signal.SIGKILL)


def test_invalid_mute_stop_grace_warns_and_falls_back(tmp_path: Path) -> None:
    """The stop grace is read like every other launcher number, so a bad value
    names itself instead of turning the reap into a zero-second window."""
    _setup(tmp_path)
    r = _launch(tmp_path, extra_env={"MUTE_POLL_STOP_GRACE_SEC": "later"})
    assert r.returncode == 0, r.stderr
    assert "MUTE_POLL_STOP_GRACE_SEC invalid ('later'); using 5" in r.stderr


def test_platform_backup_leaves_no_staging_file(tmp_path: Path) -> None:
    """The platform.cfg backup is written to a staging file and renamed, so a
    half-written copy can never occupy the slot the next launch restores from.
    A completed run must leave the install with neither the backup nor the
    staging file behind."""
    game = _setup(tmp_path)
    r = _launch(tmp_path)
    assert r.returncode == 0, r.stderr
    leftovers = sorted(
        p.name for p in game.iterdir() if p.name.startswith("platform.cfg.re-localbak")
    )
    assert leftovers == [], leftovers


def test_invalid_mute_timeout_warns_and_falls_back(tmp_path: Path) -> None:
    """CLIENT_MUTE_TIMEOUT is checked in the launcher that announces the poll
    window, so a bad value names itself instead of only failing later."""
    _setup(tmp_path)
    r = _launch(tmp_path, mute=True, extra_env={"CLIENT_MUTE_TIMEOUT": "soon"})
    assert r.returncode == 0, r.stderr
    assert "CLIENT_MUTE_TIMEOUT invalid ('soon'); using 60" in r.stderr
    assert "polling up to 60s" in r.stdout


def test_compat_derives_from_game_library(tmp_path: Path) -> None:
    """A game installed under a second-disk library gets its Proton prefix
    (<library>/compatdata/<appid>) derived from GAME, so the direct-Proton
    branch keeps running instead of degrading to steam -applaunch."""
    game = tmp_path / "library" / "steamapps" / "common" / "Game"
    _setup(tmp_path, game_dir=game)
    # The launcher's search looks next to GAME's library; plant a usable
    # Proton exactly where "${GAME%/common/*}/common/Proton - Experimental"
    # resolves, and pre-create the derived compatdata dir it checks with -d.
    library_root = tmp_path / "library" / "steamapps"
    proton = library_root / "common" / "Proton - Experimental" / "proton"
    proton.parent.mkdir(parents=True)
    proton.write_text('#!/usr/bin/env bash\nshift\nexec "$@"\n', encoding="utf-8")
    proton.chmod(proton.stat().st_mode | stat.S_IEXEC)
    (library_root / "compatdata" / "251570").mkdir(parents=True)
    r = _launch(tmp_path, extra_env={"GAME": str(game), "COMPAT": None})
    assert r.returncode == 0, r.stderr
    # Log dir under the DERIVED prefix proves which COMPAT was used.
    logdir = (
        library_root
        / "compatdata"
        / "251570"
        / "pfx"
        / "drive_c"
        / "users"
        / "steamuser"
        / "AppData"
        / "Roaming"
        / "7DaysToDie"
        / "logs"
    )
    assert logdir.is_dir(), r.stdout
    # Direct-Proton branch taken, not the steam fallback.
    assert "Proton:" in r.stdout
    # The derived branch must still forward the launcher's contract flags.
    argv = _argv(tmp_path)
    assert "-noeac" in argv
    assert "-force-d3d11" in argv
    assert "-skipintro" in argv


def test_steam_fallback_keeps_connect_and_env(tmp_path: Path) -> None:
    """Without a usable Proton the steam -applaunch fallback must still carry
    -noeac, the GFX_API flag, the forwarded -connect= arg, and the canonical
    7DTD_CONNECT env. GFX_API is honoured on both launch paths: Unity takes
    the first -force-* argument it is given, so a path that dropped the flag
    would leave GFX_API silently doing nothing there."""
    _setup(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    steam_argv = tmp_path / "steam-argv.txt"
    steam_env = tmp_path / "steam-connect-env.txt"
    _write_executable(bin_dir / "steam", STEAM_STUB)
    r = _launch(
        tmp_path,
        connect="127.0.0.1:27025",
        # This test IS the fallback: PROTON pinned to None skips the default
        # injection, and its recording stub shadows the guard on PATH.
        extra_env={
            "PATH": stub_path(bin_dir),
            "STEAM_ARGV": str(steam_argv),
            "STEAM_ENV_CONNECT": str(steam_env),
            "PROTON": None,
            "COMPAT": None,
        },
    )
    assert r.returncode == 0, r.stderr
    argv = steam_argv.read_text(encoding="utf-8").splitlines()
    assert argv == [
        "-applaunch",
        "251570",
        "-noeac",
        "-force-d3d11",
        "-skipintro",
        "-SkipNewsScreen=true",
        "-disablenativeinput",
        "-connect=127.0.0.1:27025",
    ]
    # Steam does not reliably pass -connect=; the env is the reliable channel.
    assert steam_env.read_text(encoding="utf-8").strip() == "127.0.0.1:27025"


def test_host_steam_is_never_reached(tmp_path: Path) -> None:
    """The fallback with no stub steam must hit the guard, not the host client:
    a real steam here bootstraps gigabytes into the fake HOME and opens a
    window on the developer's desktop."""
    _setup(tmp_path)
    r = _launch(tmp_path, extra_env={"PROTON": None, "COMPAT": None})
    assert "guard: unexpected host steam launch" in r.stderr, r.stderr
    # The guard's exit status must propagate through the launcher, not be
    # swallowed: a silent 0 would make the fallback look like it launched.
    assert r.returncode == STEAM_GUARD_EXIT_STATUS, r.returncode


def _pactl_invocation_log(tmp_path: Path) -> tuple[str, Path]:
    """PATH stub whose pactl appends every call it receives, and that log.

    The opt-out tests assert the log stays empty, so a pactl call the
    launcher failed to suppress fails the test instead of passing silently.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    mute_log = tmp_path / "mute.log"
    mute_log.touch()
    _write_executable(
        bin_dir / "pactl",
        f"printf '%s\\n' \"$*\" >>{shlex.quote(str(mute_log))}\n",
    )
    return stub_path(bin_dir), mute_log


def _real_pactl_stub(tmp_path: Path) -> tuple[str, Path, Path]:
    """PATH carrying the shared pactl double, its stream list, and its log.

    The mute helper mutes only the matching sink inputs, so these tests read
    the log to tell a real mute from a launch that merely claimed one.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    streams = tmp_path / "streams.json"
    streams.write_text(STREAMS_JSON, encoding="utf-8")
    mute_log = tmp_path / "mute.log"
    mute_log.touch()
    shutil.copyfile(PACTL_STUB, bin_dir / "pactl")
    (bin_dir / "pactl").chmod((bin_dir / "pactl").stat().st_mode | stat.S_IEXEC)
    return stub_path(bin_dir), streams, mute_log


@pytest.mark.skipif(shutil.which("jq") is None, reason="mute filter needs jq")
def test_default_mute_mutes_game_stream_via_launch(tmp_path: Path) -> None:
    """Default-on mute end to end: the poller started by launch_client must
    mute the game's sink input and leave unrelated streams alone."""
    _setup(tmp_path, game_run_seconds=2)
    path, streams, mute_log = _real_pactl_stub(tmp_path)
    r = _launch(
        tmp_path,
        mute=True,
        extra_env={
            "PATH": path,
            "PACTL_JSON": str(streams),
            "PACTL_LOG": str(mute_log),
        },
    )
    assert r.returncode == 0, r.stderr
    assert "Client mute: on" in r.stdout
    muted = mute_log.read_text(encoding="utf-8").splitlines()
    assert "set-sink-input-mute 7 1" in muted
    assert "set-sink-input-mute 9 1" not in muted


def test_client_mute_opt_out_never_invokes_pactl(tmp_path: Path) -> None:
    _setup(tmp_path)
    path, mute_log = _pactl_invocation_log(tmp_path)
    r = _launch(
        tmp_path,
        extra_env={"PATH": path, "CLIENT_MUTE": "0"},
    )
    assert r.returncode == 0, r.stderr
    assert "Client mute" not in r.stdout
    assert mute_log.read_text(encoding="utf-8") == ""


def test_unknown_client_mute_token_warns_and_stays_on(tmp_path: Path) -> None:
    """A token outside the documented table reads as ON, like the mod's
    EnvFlags does for the 7DTD_CONNECT_* flags, and says so: silently
    coercing a typo made CLIENT_MUTE=ture indistinguishable from a
    deliberate setting."""
    _setup(tmp_path)
    path, _mute_log = _pactl_invocation_log(tmp_path)
    r = _launch(
        tmp_path,
        mute=True,
        extra_env={"PATH": path, "CLIENT_MUTE": "ture"},
    )
    assert r.returncode == 0, r.stderr
    assert "CLIENT_MUTE='ture' is not a documented boolean" in r.stderr
    assert "Client mute: on" in r.stdout


@pytest.mark.parametrize("value", [" 0", "OFF ", " No\t"])
def test_client_mute_opt_out_tolerates_surrounding_whitespace(tmp_path: Path, value: str) -> None:
    """A padded opt-out is still the opt-out. The launcher case-folds but did
    not trim, so CLIENT_MUTE=" 0" read as "any other non-empty value" and kept
    muting, contradicting the documented boolean table and diverging from the
    mod's EnvFlags twin and from the CLIENT_PLATFORM gate right below it."""
    _setup(tmp_path)
    path, mute_log = _pactl_invocation_log(tmp_path)
    r = _launch(
        tmp_path,
        extra_env={"PATH": path, "CLIENT_MUTE": value},
    )
    assert r.returncode == 0, r.stderr
    assert "Client mute" not in r.stdout
    assert mute_log.read_text(encoding="utf-8") == ""


def test_client_mute_opt_out_takes_the_alias_variable(tmp_path: Path) -> None:
    """The documented alias carries the same opt-out table, padded values
    included; CLIENT_MUTE= empty must fall through to it, not to the default."""
    _setup(tmp_path)
    path, mute_log = _pactl_invocation_log(tmp_path)
    r = _launch(
        tmp_path,
        extra_env={
            "PATH": path,
            "CLIENT_MUTE": "",
            "SEVEN_DAYS_TO_DIE_CLIENT_MUTE": " off ",
        },
    )
    assert r.returncode == 0, r.stderr
    assert "Client mute" not in r.stdout
    assert mute_log.read_text(encoding="utf-8") == ""


@pytest.mark.skipif(shutil.which("jq") is None, reason="mute filter needs jq")
def test_blank_client_mute_keeps_the_mute_on_default(tmp_path: Path) -> None:
    """A blank value is not an opt-out. Trimming must not turn CLIENT_MUTE=" "
    into an explicit "leave audio on": blank means the documented default,
    which is muted, and that is how the mod's EnvFlags.IsSetOn reads a
    whitespace-only value for the 7DTD_CONNECT_* flags."""
    _setup(tmp_path, game_run_seconds=2)
    path, streams, mute_log = _real_pactl_stub(tmp_path)
    r = _launch(
        tmp_path,
        extra_env={
            "PATH": path,
            "PACTL_JSON": str(streams),
            "PACTL_LOG": str(mute_log),
            "CLIENT_MUTE": " ",
        },
    )
    assert r.returncode == 0, r.stderr
    assert "Client mute: on" in r.stdout
    assert "set-sink-input-mute 7 1" in mute_log.read_text(encoding="utf-8").splitlines()


PROTON_PATHS = ROOT / "scripts" / "proton_paths.sh"


def _resolve_compat(game: str, appid: str, steam_root: str, compat: str = "") -> str:
    """Run scripts/proton_paths.sh resolve_compat in a clean bash."""
    script = f"source {shlex.quote(str(PROTON_PATHS))} && resolve_compat " + " ".join(
        shlex.quote(a) for a in (game, appid, steam_root, compat)
    )
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()


def test_resolve_compat_derives_second_library_prefix() -> None:
    """The launcher writes its log under GAME's own library prefix and
    one_shot_join.sh reads it back through the same helper: a second-disk
    install must resolve to <library>/compatdata/<appid>, not the default
    root, or the join poll watches an empty file and reports timeouts."""
    assert (
        _resolve_compat(
            "/disks/b/steamapps/common/7 Days To Die",
            "251570",
            "/home/u/.local/share/Steam",
        )
        == "/disks/b/steamapps/compatdata/251570"
    )


def test_resolve_compat_explicit_override_wins() -> None:
    assert (
        _resolve_compat(
            "/disks/b/steamapps/common/Game",
            "251570",
            "/home/u/.local/share/Steam",
            "/custom/compat",
        )
        == "/custom/compat"
    )


def test_resolve_compat_falls_back_to_steam_root() -> None:
    assert _resolve_compat("/opt/games/Game", "251570", "/steamroot") == (
        "/steamroot/steamapps/compatdata/251570"
    )


def test_harnesses_resolve_log_prefix_through_shared_helper() -> None:
    """The join harnesses must take the client-log prefix from proton_paths.sh,
    never from their own copy of the rule: duplicated derivation is exactly how
    second-disk installs drifted into polling a log the launcher never wrote."""
    for name in ("one_shot_join.sh", "zero_nre_join_loop.sh"):
        src = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "proton_paths.sh" in src, name
        assert "resolve_compat" in src, name


def _resolve_prefix_user(compat: str) -> str:
    """Run scripts/proton_paths.sh resolve_prefix_user in a clean bash."""
    script = f"source {shlex.quote(str(PROTON_PATHS))} && resolve_prefix_user " + shlex.quote(
        compat
    )
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()


def test_resolve_prefix_user_prefers_steamuser(tmp_path: Path) -> None:
    """Proton's own prefix account, present alongside another, is the answer."""
    users = tmp_path / "pfx" / "drive_c" / "users"
    (users / "steamuser").mkdir(parents=True)
    (users / "runner").mkdir()
    assert _resolve_prefix_user(str(tmp_path)) == "steamuser"


def test_resolve_prefix_user_uses_the_account_the_prefix_has(tmp_path: Path) -> None:
    """A prefix whose account is not steamuser: every log path in the repo is
    built from this name, so a hardcoded steamuser made the launcher write a
    path no client writes and the harnesses poll an empty one."""
    (tmp_path / "pfx" / "drive_c" / "users" / "deck").mkdir(parents=True)
    assert _resolve_prefix_user(str(tmp_path)) == "deck"


def test_resolve_prefix_user_falls_back_to_steamuser(tmp_path: Path) -> None:
    """A fresh prefix (nothing under users/) and an ambiguous one both keep the
    Proton default, so a first run behaves exactly as before."""
    assert _resolve_prefix_user(str(tmp_path)) == "steamuser"
    users = tmp_path / "pfx" / "drive_c" / "users"
    (users / "alice").mkdir(parents=True)
    (users / "bob").mkdir()
    assert _resolve_prefix_user(str(tmp_path)) == "steamuser"


def test_every_script_builds_the_log_path_from_the_resolved_user() -> None:
    """No script may hardcode the prefix account again: the launcher, the join
    harness and the NRE loop must all name the same user, or one of them reads
    a log the other never wrote."""
    for name in ("launch_client.sh", "one_shot_join.sh", "zero_nre_join_loop.sh"):
        src = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "resolve_prefix_user" in src, name
        assert "users/steamuser" not in src, name
