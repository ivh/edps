With this `pyproject.toml` you should be able to run ESO's `pyesorex` and `edps`
directly with [uv](https://docs.astral.sh/uv/), like so:

```bash
uv sync          # install dependencies into .venv
uv run pyesorex  # see if pyesorex runs, prints help info
uv run edps -lw  # start EDPS and list workflows
uv run edps-gui  # start the EDPS GUI, opens in browser
```

Note that it uses the re-packaged `pycpl` from [here](https://github.com/ivh/pycpl).

## Running a workflow without the server: `edps-run`

`edps` is a client that starts `edps-server` in the background and talks to it over
HTTP on port 5000, with config only from `~/.edps/application.properties`.
`edps-run` (`edps_run.py`) drives the same EDPS engine in-process instead, the way
EDPS's own integration tests do, waits for all jobs and exits non-zero if any failed:

```bash
env -u DYLD_LIBRARY_PATH uv run edps-run -w crires.crires_wkf \
    -i ~/CRIRES_Y/raw ~/pipes/kitinstall/share/esopipes/datastatic/cr2re-1.6.10 \
    -t science_nodding --esorex esorex \
    --recipe-dir ~/pipes/kitinstall/lib/esopipes-plugins/cr2re-1.6.14 -o run1
```

- Everything (job dirs, job DB, `edps.log`, packaged products) goes under `-o`, so runs
  are independent: no shared port, no stale jobs, no `edps -r` needed.
- `~/.edps/application.properties` is the base config; `--workflow-dir`, `--esorex`,
  `--cores` and `--set SECTION OPTION VALUE` override it per run. `-t/-m/-wp/-rp/-wps/-rps/-od`
  work as in `edps`.
- `--recipe-dir` sets `ESOREX_PLUGIN_DIR` and `PYESOREX_PLUGIN_DIR`. Recipes built against a
  separately installed CPL (e.g. kitinstall) need the C `esorex` (`--esorex esorex`);
  pyesorex aborts on them with "CPL memory management subsystem is not initialized".
- EDPS writes the full environment into every job's `cmdline.sh`; `edps-run` drops
  `*KEY*/*TOKEN*/*SECRET*/*PASSWORD*` variables first (`--keep-secrets` to disable).
- It uses EDPS internals (`edps.scripts.server.setup_edps_from_dict`, `EDPS.process_data`),
  not a public API, so check it after EDPS upgrades. It is installed under its own name
  because a project script called `edps` gets silently overwritten by the EDPS package's.

From elsewhere: `uv run --project ~/edps edps-run ...`

## Notes

Apart from that, there are a few random markdown files, resulting from conversations
with ClaudeCode.
