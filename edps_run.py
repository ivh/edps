# /// script
# requires-python = ">=3.12"
# dependencies = ["edps", "pyesorex", "pycpl", "numpy<2.4"]
#
# [tool.uv.sources]
# pycpl = { index = "pycpl" }
#
# [[tool.uv.index]]
# name = "pycpl"
# url = "https://ivh.github.io/pycpl/simple/"
#
# [[tool.uv.index]]
# name = "eso"
# url = "https://ftp.eso.org/pub/dfs/pipelines/libraries/"
# ///
"""Run an EDPS workflow in-process, without the edps-server / client split.

Drives the same EDPS object the server wraps (as EDPS's own integration tests do),
blocks until all jobs finish, and exits non-zero if any job failed.

    uv run edps-run -w crires.crires_wkf -i raw/ static/ -t science_nodding -o run1
    uv run https://ivh.github.io/edps/edps_run.py ...   # standalone, deps from the header

Everything (job dirs, job DB, log, packaged products) goes under the -o directory,
so runs are independent and need no reset.
"""
import os
import sys

# A DYLD_LIBRARY_PATH holding a system CPL would shadow the one bundled with pycpl.
# dyld reads it only at process start, so dropping it means re-exec'ing ourselves.
if sys.platform == "darwin" and "DYLD_LIBRARY_PATH" in os.environ:
    env = {k: v for k, v in os.environ.items() if k != "DYLD_LIBRARY_PATH"}
    os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], env)

import argparse
import atexit
import configparser
import glob
import graphlib
import json
import logging
import re
import shutil
import tempfile
import time
from collections import Counter
from pathlib import Path

from edps.client.ProcessingJobStatus import ProcessingJobStatus as S
from edps.client.ProcessingRequest import ProcessingRequest
from edps.client.ReportsConfiguration import ReportsConfiguration
from edps.client.RequestParameters import RequestParameters
from edps.config.configuration import Configuration
from edps.scripts.server import setup_edps_from_dict

REPORT_TYPES = {"raw": ["RAW"], "reduced": ["REDUCED"], "all": ["RAW", "REDUCED"], "none": []}


def logging_config(logfile: Path, verbose: bool) -> dict:
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"std": {"format": "%(asctime)s %(levelname)5s [%(threadName)s] %(name)s : %(message)s"}},
        "handlers": {
            "console": {"class": "logging.StreamHandler", "stream": "ext://sys.stderr", "formatter": "std",
                        "level": "INFO" if verbose else "WARNING"},
            "file": {"class": "logging.FileHandler", "filename": str(logfile), "formatter": "std", "level": "INFO"},
        },
        "root": {"level": "INFO", "handlers": ["console", "file"]},
    }


def load_config(config_file: Path, overrides: dict) -> Configuration:
    # unlike edps.scripts.server.load_config, tolerates a missing file / missing sections
    config = configparser.ConfigParser()
    config.read(config_file)
    for section, params in overrides.items():
        if not config.has_section(section):
            config.add_section(section)
        for option, value in params.items():
            config.set(section, option, value)
    return Configuration(config)


def alias_workflow_dirs(workflow_dir: str) -> str:
    """EDPS takes the package name from the directory name, so a source tree's workflows/
    holding crires_wkf.py is invisible; expose such dirs as <tmp>/crires instead."""
    tmp = None
    entries = []
    for entry in (e.strip() for e in workflow_dir.split(",") if e.strip()):
        d = Path(entry).expanduser().resolve()
        pkgs = {f.name.split("_")[0] for f in d.glob("*_wkf.py")} if d.is_dir() else set()
        if len(pkgs) != 1 or d.name in pkgs:
            entries.append(str(d))
            continue
        if tmp is None:
            tmp = Path(tempfile.mkdtemp(prefix="edps-run-wkf-"))
            atexit.register(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / pkgs.pop()).symlink_to(d)
        entries.append(str(tmp))
    return ",".join(dict.fromkeys(entries))


def list_workflows(a) -> int:
    from edps.scripts import server
    overrides = {"application": {"workflow_dir": alias_workflow_dirs(a.workflow_dir)}} if a.workflow_dir else {}
    if a.esorex:
        overrides["executor"] = {"esorex_path": a.esorex}
    config = load_config(Path(a.config or "~/.edps/application.properties").expanduser(), overrides)
    # same fallback as setup_edps_from_dict, without starting EDPS
    esorex_path = Path(shutil.which(config.esorex_path) or config.esorex_path)
    workflow_dir = config.workflow_dir or str(esorex_path.parent.parent / "share/esopipes/workflows")
    server.server_logger = logging.getLogger("ServerController")  # workflow_autodiscovery logs via this global
    workflows = server.workflow_autodiscovery(workflow_dir)
    if not workflows:
        print(f"no workflows found in {workflow_dir}", file=sys.stderr)
        return 1
    for name in sorted(workflows):
        print(f"{name}  {Path(workflows[name]).resolve()}")
    return 0


def parse_args():
    p = argparse.ArgumentParser(prog="edps-run", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-w", "--workflow", help='e.g. "crires.crires_wkf" (required unless -lw)')
    p.add_argument("-i", "--inputs", nargs="+", help="input files or directories (required unless -lw)")
    p.add_argument("-t", "--targets", nargs="*", default=[], help="target tasks")
    p.add_argument("-m", "--meta-targets", nargs="*", default=None,
                   help="meta-targets (default: science, if no -t given)")
    p.add_argument("-o", "--output-dir", default="edps_run", help="run directory (default: ./edps_run)")
    p.add_argument("--config",
                   help="base EDPS properties file; the run-specific paths are overridden "
                        "(default: ~/.edps/application.properties if it exists, else EDPS defaults)")
    p.add_argument("--workflow-dir", help="override [application] workflow_dir (comma-separated); "
                        "a dir holding <pkg>_wkf.py but not named <pkg> is aliased")
    p.add_argument("--esorex", help="override [executor] esorex_path, e.g. a wrapper for a scratch build")
    p.add_argument("--recipe-dir", help="sets (PY)ESOREX_PLUGIN_DIR, e.g. $CPLDIR/lib/esopipes-plugins/cr2re-1.6.14")
    p.add_argument("--keep-secrets", action="store_true",
                   help="don't drop *KEY*/*TOKEN*/*SECRET*/*PASSWORD* env vars (EDPS writes the env into cmdline.sh)")
    p.add_argument("--cores", type=int, help="override [executor] cores")
    p.add_argument("--set", nargs=3, action="append", metavar=("SECTION", "OPTION", "VALUE"), default=[],
                   help="any other config override")
    p.add_argument("-wp", "--workflow-param", nargs=2, action="append", metavar=("PARAM", "VALUE"), default=[])
    p.add_argument("-rp", "--recipe-param", nargs=3, action="append", metavar=("TASK", "PARAM", "VALUE"),
                   default=[])
    p.add_argument("-wps", "--workflow-parameter-set")
    p.add_argument("-rps", "--recipe-parameter-set")
    p.add_argument("-rt", "--report-type", choices=REPORT_TYPES, default="none")
    p.add_argument("-lw", "--list-workflows", action="store_true", help="list available workflows and exit")
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="classify and associate only, print the jobs that would run (-v: with files)")
    p.add_argument("-c", "--classify", action="store_true", help="print each input file's category and exit")
    p.add_argument("-od", "--organize-data", action="store_true", help="association only, print jobs as JSON")
    p.add_argument("-v", "--verbose", action="store_true", help="EDPS INFO log on stderr (always in edps.log)")
    a = p.parse_args()
    if not a.list_workflows and not (a.workflow and a.inputs):
        p.error("-w and -i are required (unless -lw)")
    return a


def main():
    a = parse_args()
    if a.list_workflows:
        return list_workflows(a)
    if a.dry_run or a.classify or a.organize_data:
        out = Path(tempfile.mkdtemp(prefix="edps-run-dry-"))
        atexit.register(shutil.rmtree, out, ignore_errors=True)
    else:
        out = Path(a.output_dir).expanduser().resolve()
    jobs_dir = out / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    config_file = Path(a.config or "~/.edps/application.properties").expanduser()
    if a.config and not config_file.is_file():
        sys.exit(f"config file not found: {config_file}")

    # jobs inherit this process's environment, and EDPS dumps all of it into each job's cmdline.sh
    if a.recipe_dir:
        os.environ["PYESOREX_PLUGIN_DIR"] = os.environ["ESOREX_PLUGIN_DIR"] = str(Path(a.recipe_dir).expanduser())
    if not a.keep_secrets:
        for k in [k for k in os.environ if re.search(r"KEY|TOKEN|SECRET|PASSWORD", k, re.I)]:
            del os.environ[k]

    overrides = {
        "executor": {"base_dir": str(jobs_dir), "resume_on_startup": "False"},
        "repository": {"path": str(jobs_dir / "db.json"), "truncate": "False"},
        "packager": {"package_base_dir": str(out / "products")},
        "cleanup": {"enabled": "False"},
    }
    if a.workflow_dir:
        overrides.setdefault("application", {})["workflow_dir"] = alias_workflow_dirs(a.workflow_dir)
    if a.esorex:
        overrides["executor"]["esorex_path"] = a.esorex
    if a.cores:
        overrides["executor"]["cores"] = str(a.cores)
    for section, option, value in a.set:
        overrides.setdefault(section, {})[option] = value

    recipe_params = {}
    for task, name, value in a.recipe_param:
        recipe_params.setdefault(task, {})[name] = value
    meta_targets = a.meta_targets if a.meta_targets is not None else ([] if a.targets else ["science"])
    request = ProcessingRequest(
        workflow=a.workflow,
        inputs=[str(Path(i).expanduser().resolve()) for i in a.inputs],
        targets=a.targets,
        meta_targets=meta_targets,
        parameters=RequestParameters(workflow_parameter_set=a.workflow_parameter_set,
                                     workflow_parameters=dict(a.workflow_param),
                                     recipe_parameter_set=a.recipe_parameter_set,
                                     recipe_parameters=recipe_params),
        package_base_dir=str(out / "products"),
        reports_configuration=ReportsConfiguration(task_names=["ALL"], report_types=REPORT_TYPES[a.report_type]),
    )

    edps = setup_edps_from_dict(load_config(config_file, overrides),
                                logging_config(out / "edps.log", a.verbose))
    try:
        if a.workflow not in edps.workflows:
            print(f"workflow {a.workflow!r} not found; known: {', '.join(sorted(edps.workflows))}",
                  file=sys.stderr)
            return 2
        if a.classify:
            for f in sorted(edps.classify_files(request), key=lambda f: f.name):
                print(f.name, f.category or "NONE")
            return 0
        if a.organize_data:
            jobs = edps.organise_data(request)
            print(json.dumps([json.loads(j.model_dump_json()) for j in jobs], indent=2))
            return 0
        if a.dry_run:
            return dry_run(edps, request, a.verbose)
        return run(edps, request, jobs_dir)
    finally:
        edps.shutdown()


def dry_run(edps, request, verbose: bool) -> int:
    files = edps.classify_files(request)
    jobs = edps.organise_data(request)
    cats = Counter(f.category or "unclassified" for f in files)
    print(f"{len({f.name for f in files})} input files classified:")
    for cat, n in sorted(cats.items(), key=lambda c: (-c[1], c[0])):
        print(f"  {n:5d}  {cat}")

    used = {f.name for j in jobs for f in j.input_files + j.associated_files}
    unused = Counter(f.category or "unclassified" for f in files if f.name not in used)
    if unused:
        print(f"{sum(unused.values())} not used by any job: "
              + ", ".join(f"{c}×{n}" for c, n in sorted(unused.items())))
    if not jobs:
        print("no jobs would be created")
        return 1

    by_id = {j.job_id: j for j in jobs}
    deps = {j.job_id: [d for d in j.input_job_ids + j.associated_job_ids if d in by_id] for j in jobs}
    ts = graphlib.TopologicalSorter(deps)
    ts.prepare()
    order = []
    while ts.is_active():
        ready = sorted(ts.get_ready(), key=lambda jid: (by_id[jid].mjdobs or 0, by_id[jid].task_name))
        order += ready
        ts.done(*ready)
    num = {jid: i for i, jid in enumerate(order, 1)}
    tw = max(len(j.task_name) for j in jobs)
    rw = max(len(j.command or "") for j in jobs)

    def cat_counts(fs):
        return " ".join(f"{c}×{n}" if n > 1 else c for c, n in sorted(Counter(f.category for f in fs).items()))

    print(f"\n{len(jobs)} jobs, in execution order:")
    for jid in order:
        j = by_id[jid]
        flag = "" if j.complete else "  INCOMPLETE"
        line = f"{num[jid]:3d}  {j.task_name:{tw}s}  {j.command or '':{rw}s}  {cat_counts(j.input_files)}"
        if j.associated_files:
            line += f"  + {cat_counts(j.associated_files)}"
        if deps[jid]:
            line += "  <- " + ",".join(str(num[d]) for d in sorted(deps[jid], key=num.get))
        print(line + flag)
        if verbose:
            if j.setup:
                print("       setup: " + " ".join(f"{k}={v}" for k, v in j.setup.items()))
            for f in sorted(j.input_files + j.associated_files, key=lambda f: (f.category, f.name)):
                print(f"       {f.category:20s} {f.name}")
    return 0 if all(j.complete for j in jobs) else 1


def run(edps, request, jobs_dir: Path) -> int:
    t0 = time.time()
    resp = edps.process_data(request)
    jobs = {j.job_id: j.task_name for j in resp.jobs}
    for j in resp.incomplete_jobs:
        print(f"incomplete (not run): {j.task_name} {j.job_id}", file=sys.stderr)
    if resp.files_with_no_jobs:
        print(f"{len(resp.files_with_no_jobs)} input files not used by any job", file=sys.stderr)
    if not jobs:
        print("no jobs created", file=sys.stderr)
        return 1

    status = {}
    while True:
        status = {jid: edps.get_job_status(jid).status for jid in jobs}
        pending = sum(s in (S.CREATED, S.RUNNING) for s in status.values())
        done = len(jobs) - pending
        if sys.stderr.isatty():
            print(f"\r{time.time() - t0:6.0f}s  {done}/{len(jobs)} jobs done", end="", file=sys.stderr)
        if not pending:
            break
        time.sleep(1)
    if sys.stderr.isatty():
        print(file=sys.stderr)

    order = sorted(jobs, key=lambda jid: edps.get_job_details(jid).completion_date or "")
    width = max(len(t) for t in jobs.values())
    for jid in order:
        dirs = glob.glob(str(jobs_dir / "*" / jobs[jid] / jid))
        print(f"{status[jid].value:9s} {jobs[jid]:{width}s} {dirs[0] if dirs else jid}")
    failed = [jid for jid, s in status.items() if s != S.COMPLETED]
    print(f"{len(jobs) - len(failed)}/{len(jobs)} jobs completed in {time.time() - t0:.0f}s, "
          f"log: {jobs_dir.parent / 'edps.log'}")
    return 1 if failed or resp.incomplete_jobs else 0


if __name__ == "__main__":
    sys.exit(main())
