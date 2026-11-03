#!/usr/bin/env python3
"""Build the production image `nfo-kestra:prod` (Kestra + worker + nfo_pipeline in one container).

    python kestra/prod/build_image.py [--pipeline-repo PATH] [--tag nfo-kestra:prod]
    python kestra/prod/build_image.py --push docker.io/<user>/<repo>:<tag>      # explicit: publishes the image

The context is assembled in kestra/prod/.build (git-ignored): nfo_pipeline is copied UNCHANGED from the options-dashboard
repo's working tree, so what you built is what you tested. The commit it came from is baked in as NFO_CODE_REVISION (the
ledger's code_revision); a `-dirty` suffix means nfo_pipeline had uncommitted or untracked files, and the script says which.
Commit them first for a reproducible production image.
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
KESTRA = HERE.parent
DEFAULT_REPO = Path.home() / "Desktop" / "Options terminal finflock" / "backend" / "options-dashboard"


def run(*cmd, cwd=None, capture=False):
    result = subprocess.run(cmd, cwd=cwd, text=True, capture_output=capture)
    if result.returncode:
        sys.exit(f"command failed ({result.returncode}): {' '.join(map(str, cmd))}\n{result.stderr if capture else ''}")
    return result.stdout.strip() if capture else ""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pipeline-repo", default=str(DEFAULT_REPO))
    parser.add_argument("--tag", default="nfo-kestra:prod")
    parser.add_argument("--push", metavar="REF", help="also tag and push to this registry reference (publishes the image)")
    args = parser.parse_args()

    repo = Path(args.pipeline_repo)
    package = repo / "nfo_pipeline"
    if not (package / "service.py").is_file():
        sys.exit(f"{package} does not look like the pipeline package (service.py missing)")

    revision = run("git", "rev-parse", "HEAD", cwd=repo, capture=True)
    dirty = run("git", "status", "--porcelain", "--", "nfo_pipeline", cwd=repo, capture=True)
    if dirty:
        revision += "-dirty"
        print("WARNING: nfo_pipeline has uncommitted/untracked files; the image will carry them, and its revision is "
              f"{revision[:12]}...-dirty:\n" + "\n".join("   " + line for line in dirty.splitlines()))

    ctx = HERE / ".build"
    shutil.rmtree(ctx, ignore_errors=True)
    ctx.mkdir()
    shutil.copytree(package, ctx / "nfo_pipeline", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(HERE / "flows", ctx / "flows")
    for source in (HERE / "Dockerfile", HERE / "start.sh", HERE / "git-shim.sh", KESTRA / "run_nightly.py", KESTRA / "spot_gateway.py", KESTRA / "dropbox_shared.py", KESTRA / "requirements.txt"):
        shutil.copy2(source, ctx / source.name)

    run("docker", "build", "-t", args.tag, "--build-arg", f"NFO_CODE_REVISION={revision}", str(ctx))
    print(f"built {args.tag} (pipeline revision {revision})")
    if args.push:
        run("docker", "tag", args.tag, args.push)
        run("docker", "push", args.push)
        digest = run("docker", "inspect", "--format", "{{index .RepoDigests 0}}", args.push, capture=True)
        print(f"pushed. Use this immutable reference in QCH: {digest}")


if __name__ == "__main__":
    main()
