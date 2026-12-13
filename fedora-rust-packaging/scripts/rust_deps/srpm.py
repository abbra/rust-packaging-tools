"""rust-deps srpm: build the source RPM and check %prep."""

from __future__ import annotations

import sys
import tempfile

from . import packages
from . import util


def cmd_srpm(args) -> None:
    failed = []
    for pkg in packages.select(args.root, args.crates, args.all):
        packages.require_spec(pkg)
        util.info(f"== {pkg.crate} {pkg.version}")
        res = util.run(
            ["spectool", "-g", "-C", str(pkg.dir), str(pkg.spec)], capture_output=True
        )
        if res.returncode:
            failed.append(pkg.crate)
            print(res.stdout + res.stderr, file=sys.stderr)
            continue
        old_srpms = set(pkg.dir.glob(f"{pkg.rpm_name}-[0-9]*.src.rpm"))
        res = util.run(
            [
                "rpmbuild",
                "-bs",
                "--define",
                f"_sourcedir {pkg.dir}",
                "--define",
                f"_srcrpmdir {pkg.dir}",
                str(pkg.spec),
            ],
            capture_output=True,
        )
        if res.returncode:
            failed.append(pkg.crate)
            print(res.stdout + res.stderr, file=sys.stderr)
            continue
        wrote = res.stdout.strip().splitlines()
        new_srpm = None
        for ln in reversed(wrote):
            if ln.startswith("Wrote: "):
                new_srpm = pkg.dir / ln.removeprefix("Wrote: ").strip().rsplit("/", 1)[-1]
                break
        for old in old_srpms:
            if new_srpm is None or old.resolve() != new_srpm.resolve():
                old.unlink(missing_ok=True)
        util.info(
            "   "
            + (wrote[-1] if wrote else f"Wrote: {pkg.rpm_name}-{pkg.version} src.rpm")
        )
        if not args.no_prep:
            with tempfile.TemporaryDirectory() as top:
                res = util.run(
                    [
                        "rpmbuild",
                        "-bp",
                        "--nodeps",
                        "--define",
                        f"_topdir {top}",
                        "--define",
                        f"_sourcedir {pkg.dir}",
                        str(pkg.spec),
                    ],
                    capture_output=True,
                )
            if res.returncode:
                if new_srpm and new_srpm.exists():
                    new_srpm.unlink(missing_ok=True)
                failed.append(pkg.crate)
                print(res.stdout[-3000:] + res.stderr, file=sys.stderr)
                continue
            util.info("   %prep ok")
        res = util.run(["rpmlint", str(pkg.spec)], capture_output=True)
        lines = res.stdout.strip().splitlines()
        summary = (lines or ["rpmlint: no output"])[-1]
        util.info(f"   {summary}")
        if res.returncode:
            for ln in lines[:-1]:
                if ": E: " in ln or ": W: " in ln:
                    util.warn(f"   {ln}")
            if res.stderr.strip():
                util.warn(res.stderr.strip())
    if failed:
        util.die(f"srpm failed for: {', '.join(failed)}")
