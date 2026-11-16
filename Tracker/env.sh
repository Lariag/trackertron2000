# Sourced by the POSIX launcher (a project's Tracker/track): tracker_python prints the python of the
# conda environment pw-tracker, the one env.bat activates for the .bat launchers. Activating conda
# from bash takes over a second, so the environment's python is looked for next to conda first
# (instant; it runs without activation), and conda itself is asked only when it is not there.
# Prints nothing else on stdout, so the CLI's output (JSON included) stays clean.
TRACKER_ENV=pw-tracker

tracker_python() {
    conda_exe=$(command -v conda) || {
        echo "track: conda not found; run env_install.bat once" >&2
        return 1
    }
    # conda is in <base>/Scripts (Windows) or <base>/bin, <base>/condabin: the environments are in <base>/envs.
    base=$(dirname "$(dirname "$conda_exe")")
    for candidate in "$base/envs/$TRACKER_ENV/python.exe" "$base/envs/$TRACKER_ENV/bin/python"; do
        if [ -x "$candidate" ]; then
            echo "$candidate"
            return 0
        fi
    done
    if eval "$(conda shell.bash hook)" && conda activate "$TRACKER_ENV" 2>/dev/null; then
        command -v python
        return 0
    fi
    echo "track: cannot find the conda environment $TRACKER_ENV; run env_install.bat once" >&2
    return 1
}
