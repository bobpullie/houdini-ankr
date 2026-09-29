"""`ankr slice` — interface contract of the network between two nodes.

    ankr slice scan --hip X.hip --from /obj/geo/A --to /obj/geo/B   # hython, offline
    ankr slice render --dump slice.json                              # dump from a live session

Output: `<docs.root>/<docs.slices_subdir>/<name>/` with `slice.md`,
`slice.json` (snapshot the next run diffs against) and an append-only
`CHANGELOG.md`, plus `<slices_subdir>/index.md` over every recorded slice.

Exit code: 1 when the slice has a cook error (or, with `--strict`, a breaking
contract change since the previous run); otherwise 0.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

import typer

from .. import slice_contract as sc
from ..config import load_config
from ..paths import slices_dir
from .hda import resolve_hython

SNAPSHOT = "slice.json"


def slice_name(dump: dict) -> str:
    network = (dump.get("network") or "").rstrip("/").rsplit("/", 1)[-1]
    a = dump["from"].rsplit("/", 1)[-1]
    b = dump["to"].rsplit("/", 1)[-1]
    return re.sub(r"[^\w.-]+", "_", f"{network}__{a}__{b}")


def run_hython_slice(hython: Path, hip: Path, from_path: str, to_path: str, workdir: Path,
                     *, cook: bool, timeout: int) -> Path:
    src_dir = Path(__file__).resolve().parents[2]
    request = workdir / "slice_request.json"
    out = workdir / "slice_dump.json"
    request.write_text(json.dumps({"hip": str(hip), "from": from_path, "to": to_path,
                                   "cook": cook, "out": str(out)}), encoding="utf-8")
    script = workdir / "slice_dump.py"
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {json.dumps(str(src_dir))})\n"
        "from ankr.slice_runtime import dump_slice\n"
        f"dump_slice({json.dumps(str(request))})\n",
        encoding="utf-8",
    )
    proc = subprocess.run([str(hython), str(script)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
    if proc.returncode != 0 or not out.exists():
        raise RuntimeError(f"hython failed (exit {proc.returncode}):\n{proc.stderr[-2000:]}")
    return out


def render_slice(dump: dict, root: Path, *, name: str | None = None) -> dict:
    """Analyze a dump and write its slice folder + the slices index."""
    analysis = sc.analyze(dump)
    folder = root / (name or slice_name(dump))
    folder.mkdir(parents=True, exist_ok=True)
    snapshot = folder / SNAPSHOT
    previous = json.loads(snapshot.read_text(encoding="utf-8")) if snapshot.exists() else None
    changes = sc.diff_analysis(previous, analysis) if previous else []

    (folder / "slice.md").write_text(sc.render_slice_md(analysis, changes), encoding="utf-8")
    snapshot.write_text(json.dumps(analysis, ensure_ascii=False, indent=1), encoding="utf-8")
    if changes:
        log = folder / "CHANGELOG.md"
        head = log.read_text(encoding="utf-8") if log.exists() else "# Slice changelog\n\n"
        block = [f"## {datetime.now():%Y-%m-%d %H:%M}", ""] + [f"- **{c.kind}** {c.message}" for c in changes]
        log.write_text(head + "\n".join(block) + "\n\n", encoding="utf-8")

    analyses = {}
    for snap in sorted(root.glob(f"*/{SNAPSHOT}")):
        try:
            analyses[snap.parent.name] = json.loads(snap.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
    (root / "index.md").write_text(sc.render_slices_index(analyses), encoding="utf-8")
    return {"folder": folder, "analysis": analysis, "changes": changes}


def _report(result: dict, strict: bool) -> int:
    a = result["analysis"]
    fs = a["findings"]
    typer.echo(f"slice:     {result['folder']}")
    typer.echo(f"nodes:     {a['node_count']}  ({a['from']} → {a['to']})")
    typer.echo(f"requires:  {', '.join(a['requires']) or '—'}")
    typer.echo(f"provides:  {', '.join(a['provides']) or '—'}")
    typer.echo(f"removes:   {', '.join(a['removes']) or '—'}")
    typer.echo(f"findings:  {sum(f['severity'] == sc.ERROR for f in fs)} errors, "
               f"{sum(f['severity'] == sc.WARNING for f in fs)} warnings")
    breaking = [c for c in result["changes"] if c.kind == sc.BREAKING]
    for c in result["changes"]:
        typer.echo(f"  {c.kind}: {c.message}")
    failed = any(f["severity"] == sc.ERROR for f in fs) or (strict and breaking)
    return 1 if failed else 0


def register(app: typer.Typer) -> None:
    slice_app = typer.Typer(help="Interface contract of the network between two nodes.", no_args_is_help=True)
    app.add_typer(slice_app, name="slice")

    @slice_app.command("scan")
    def scan(
        hip: Path = typer.Option(..., "--hip", help="Hip file to load in hython (never saved)."),
        from_path: str = typer.Option(..., "--from", help="First node of the slice, e.g. /obj/geo1/A."),
        to_path: str = typer.Option(..., "--to", help="Last node of the slice (same network)."),
        name: str = typer.Option(None, "--name", help="Slice folder name. Default: <network>__<from>__<to>."),
        no_cook: bool = typer.Option(False, "--no-cook", help="Skip geometry (wiring/parms/VEX only)."),
        hython: Path = typer.Option(None, "--hython", help="hython executable. Default: config/HFS/PATH."),
        config_path: Path = typer.Option(None, "--config", "-c", help="Path to ankr.config.yaml."),
        strict: bool = typer.Option(False, "--strict", help="Fail on breaking contract changes too."),
        timeout: int = typer.Option(1200, "--timeout", help="hython timeout in seconds."),
    ) -> None:
        """Load a hip in hython, collect the slice FROM → TO, and record its contract."""
        cfg = load_config(config_path)
        exe = resolve_hython(cfg, hython)
        if exe is None:
            typer.secho("hython not found. Pass --hython or set houdini.install_root.", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2)
        with tempfile.TemporaryDirectory(prefix="ankr_slice_") as tmp:
            try:
                out = run_hython_slice(exe, hip, from_path, to_path, Path(tmp), cook=not no_cook, timeout=timeout)
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                typer.secho(str(e), fg=typer.colors.RED, err=True)
                raise typer.Exit(code=2)
            dump = json.loads(out.read_text(encoding="utf-8"))
        raise typer.Exit(code=_report(render_slice(dump, slices_dir(cfg), name=name), strict))

    @slice_app.command("render")
    def render(
        dump: Path = typer.Option(..., "--dump", help="JSON written by ankr.slice_runtime.collect_slice."),
        name: str = typer.Option(None, "--name", help="Slice folder name. Default: <network>__<from>__<to>."),
        config_path: Path = typer.Option(None, "--config", "-c", help="Path to ankr.config.yaml."),
        strict: bool = typer.Option(False, "--strict", help="Fail on breaking contract changes too."),
    ) -> None:
        """Record a slice from a dump collected in a live session."""
        cfg = load_config(config_path)
        data = json.loads(dump.read_text(encoding="utf-8"))
        raise typer.Exit(code=_report(render_slice(data, slices_dir(cfg), name=name), strict))
