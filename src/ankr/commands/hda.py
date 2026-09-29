"""`ankr hda` — HDA interface contract registry.

    ankr hda scan              # hython reads every library in hda_search_paths
    ankr hda scan -p LIB       # rescan some libraries; other registered types are kept
    ankr hda render --dump X   # render a dump collected elsewhere (e.g. live session)

Output lives in `<docs.root>/<docs.hda_registry_subdir>/`:
`index.md`, one `<type>.md` per definition, `contracts.json` (the snapshot the
next scan diffs against) and an append-only `CHANGELOG.md`.

Exit code: 1 when any definition has an error finding (or, with `--strict`,
a breaking change since the previous scan); otherwise 0.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

import typer

from .. import hda_contract as hc
from ..config import AnkrConfig, load_config
from ..hou_runtime import is_vendor_hda_namespace
from ..paths import hda_registry_dir, hda_search_paths, houdini_install_root

LIBRARY_SUFFIXES = (".hda", ".hdalc", ".hdanc", ".otl", ".otllc", ".otlnc")
SNAPSHOT = "contracts.json"


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def discover_libraries(roots: list[Path]) -> list[Path]:
    """Library files directly inside each root (or the root itself if a file)."""
    found: list[Path] = []
    for root in roots:
        if root.is_file() and root.suffix.lower() in LIBRARY_SUFFIXES:
            found.append(root)
        elif root.is_dir():
            found += sorted(p for p in root.iterdir() if p.is_file() and p.suffix.lower() in LIBRARY_SUFFIXES)
    return found


def resolve_hython(cfg: AnkrConfig, explicit: Path | None) -> Path | None:
    exe = "hython.exe" if os.name == "nt" else "hython"
    candidates = [explicit]
    root = houdini_install_root(cfg)
    if root:
        candidates.append(Path(root) / "bin" / exe)
    if os.environ.get("HFS"):
        candidates.append(Path(os.environ["HFS"]) / "bin" / exe)
    which = shutil.which("hython")
    candidates.append(Path(which) if which else None)
    return next((c for c in candidates if c and c.exists()), None)


def run_hython_dump(hython: Path, libraries: list[Path], workdir: Path, *, timeout: int) -> Path:
    """Run `ankr.hda_runtime.dump_contracts` inside hython; return the dump path."""
    src_dir = Path(__file__).resolve().parents[2]
    request = workdir / "hda_request.json"
    out = workdir / "hda_dump.json"
    request.write_text(json.dumps({"libraries": [str(p) for p in libraries], "out": str(out),
                                   "install": True}), encoding="utf-8")
    script = workdir / "hda_dump.py"
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {json.dumps(str(src_dir))})\n"
        "from ankr.hda_runtime import dump_contracts\n"
        f"dump_contracts({json.dumps(str(request))})\n",
        encoding="utf-8",
    )
    proc = subprocess.run([str(hython), str(script)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
    if proc.returncode != 0 or not out.exists():
        raise RuntimeError(f"hython failed (exit {proc.returncode}):\n{proc.stderr[-2000:]}")
    return out


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------


def render_registry(dump: dict, registry: Path, *, include_vendor: bool = False, partial: bool = False) -> dict:
    """Write the registry from a dump. Returns counts for the CLI summary.

    `partial=True` means the dump covers only some libraries: types absent from
    it are carried over from the previous snapshot instead of being reported
    as removed.
    """
    contracts = [c for c in dump.get("contracts", [])
                 if include_vendor or not is_vendor_hda_namespace(c["type_name"])]
    registry.mkdir(parents=True, exist_ok=True)
    snapshot = registry / SNAPSHOT
    previous = json.loads(snapshot.read_text(encoding="utf-8"))["contracts"] if snapshot.exists() else None
    if partial and previous:
        scanned = {c["type_name"] for c in contracts}
        contracts += [c for c in previous if c["type_name"] not in scanned]

    findings = hc.check_all(contracts)
    changes = hc.diff_all(previous, contracts) if previous is not None else {}

    if previous is not None:  # drop pages of types that disappeared
        current = {hc.contract_slug(c["type_name"]) for c in contracts}
        for c in previous:
            slug = hc.contract_slug(c["type_name"])
            page = registry / f"{slug}.md"
            if slug not in current and page.exists():
                page.unlink()

    for c in contracts:
        page = registry / f"{hc.contract_slug(c['type_name'])}.md"
        page.write_text(hc.render_contract_md(c, findings[c["type_name"]], changes.get(c["type_name"])),
                        encoding="utf-8")
    (registry / "index.md").write_text(
        hc.render_index_md(contracts, findings, changes,
                           houdini_version=dump.get("houdini_version", ""), errors=dump.get("errors", [])),
        encoding="utf-8")
    snapshot.write_text(json.dumps({"houdini_version": dump.get("houdini_version", ""), "contracts": contracts},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
    (registry / "findings.json").write_text(
        json.dumps(hc.findings_to_json(findings), ensure_ascii=False, indent=1), encoding="utf-8")

    if changes:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        block = [f"## {stamp}", ""]
        for t, chs in changes.items():
            block += [f"- `{t}` — **{ch.kind}** {ch.message}" for ch in chs]
        log = registry / "CHANGELOG.md"
        head = log.read_text(encoding="utf-8") if log.exists() else "# HDA contract changelog\n\n"
        log.write_text(head + "\n".join(block) + "\n\n", encoding="utf-8")

    return {
        "contracts": len(contracts),
        "errors": sum(f.severity == hc.ERROR for fs in findings.values() for f in fs),
        "warnings": sum(f.severity == hc.WARNING for fs in findings.values() for f in fs),
        "breaking": sum(ch.kind == hc.BREAKING for chs in changes.values() for ch in chs),
        "changed_types": len(changes),
        "unreadable": len(dump.get("errors", [])),
        "findings": findings,
    }


def _report(summary: dict, registry: Path, strict: bool) -> int:
    typer.echo(f"registry:   {registry}")
    typer.echo(f"contracts:  {summary['contracts']}  (unreadable libraries: {summary['unreadable']})")
    typer.echo(f"findings:   {summary['errors']} errors, {summary['warnings']} warnings")
    typer.echo(f"drift:      {summary['changed_types']} types changed, {summary['breaking']} breaking")
    for t, fs in sorted(summary["findings"].items()):
        for f in fs:
            if f.severity == hc.ERROR:
                typer.secho(f"  ✗ {t}: [{f.code}] {f.message}", fg=typer.colors.RED)
    failed = summary["errors"] > 0 or (strict and summary["breaking"] > 0)
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def register(app: typer.Typer) -> None:
    hda_app = typer.Typer(help="HDA interface contract registry (definitions → markdown + checks + drift).",
                          no_args_is_help=True)
    app.add_typer(hda_app, name="hda")

    @hda_app.command("scan")
    def scan(
        path: list[Path] = typer.Option(None, "--path", "-p",
                                        help="Library file or directory. Default: config hda_search_paths."),
        hython: Path = typer.Option(None, "--hython", help="hython executable. Default: config/HFS/PATH."),
        config_path: Path = typer.Option(None, "--config", "-c", help="Path to ankr.config.yaml."),
        include_vendor: bool = typer.Option(False, "--include-vendor", help="Keep vendor namespaces."),
        strict: bool = typer.Option(False, "--strict", help="Fail on breaking changes too."),
        timeout: int = typer.Option(600, "--timeout", help="hython timeout in seconds."),
    ) -> None:
        """Read HDA definitions with hython and write the contract registry."""
        cfg = load_config(config_path)
        roots = list(path) if path else hda_search_paths(cfg)
        libraries = discover_libraries(roots)
        if not libraries:
            typer.secho("No HDA libraries found. Pass --path or set hda_search_paths in the config.",
                        fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2)
        exe = resolve_hython(cfg, hython)
        if exe is None:
            typer.secho("hython not found. Pass --hython or set houdini.install_root.", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2)
        typer.echo(f"scanning {len(libraries)} libraries with {exe} ...")
        with tempfile.TemporaryDirectory(prefix="ankr_hda_") as tmp:
            try:
                dump_path = run_hython_dump(exe, libraries, Path(tmp), timeout=timeout)
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                typer.secho(str(e), fg=typer.colors.RED, err=True)
                raise typer.Exit(code=2)
            dump = json.loads(dump_path.read_text(encoding="utf-8"))
        registry = hda_registry_dir(cfg)
        summary = render_registry(dump, registry, include_vendor=include_vendor, partial=bool(path))
        raise typer.Exit(code=_report(summary, registry, strict))

    @hda_app.command("render")
    def render(
        dump: Path = typer.Option(..., "--dump", help="JSON written by ankr.hda_runtime.collect_contracts."),
        partial: bool = typer.Option(False, "--partial",
                                     help="Dump covers only some libraries; keep other registered types."),
        config_path: Path = typer.Option(None, "--config", "-c", help="Path to ankr.config.yaml."),
        include_vendor: bool = typer.Option(False, "--include-vendor", help="Keep vendor namespaces."),
        strict: bool = typer.Option(False, "--strict", help="Fail on breaking changes too."),
    ) -> None:
        """Render the registry from an existing dump (e.g. collected in a live session)."""
        cfg = load_config(config_path)
        registry = hda_registry_dir(cfg)
        data = json.loads(dump.read_text(encoding="utf-8"))
        summary = render_registry(data, registry, include_vendor=include_vendor, partial=partial)
        raise typer.Exit(code=_report(summary, registry, strict))

