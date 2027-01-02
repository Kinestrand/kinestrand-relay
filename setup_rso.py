"""Optional, offline RSO 0.12.0 setup for Relay."""

from pathlib import Path
import os, re, hashlib, sys, zipfile, tempfile, subprocess

ROOT = Path(__file__).resolve().parent
SHA = "b401f62a037404b42797429e74b1a0a034a3e33aaeee1bb324e4ca671560b87b"


def upgrade_existing():
    """Only Relay-managed installs. Never replace external checkouts or newer versions."""
    if os.environ.get("KINESTRAND_RELAY_RSO") == "off":
        return False
    prefix = ROOT / "optional"
    folder = prefix / (
        "RSOContextAlpha" if os.name == "nt" else "share/RSOContextAlpha"
    )
    version = folder / "src/rso_context/__init__.py"
    if not version.is_file() or not (folder / "RELEASE-FILES.txt").is_file():
        return False
    if (folder / ".git").exists() or version.resolve() != version:
        raise ValueError("Refusing to upgrade an external RSO folder")
    match = re.search(
        r'(?m)^__version__ = "(\d+)\.(\d+)\.(\d+)"', version.read_text(encoding="utf8")
    )
    if not match or tuple(map(int, match.groups())) >= (0, 12, 0):
        return False
    main(automatic=True)
    return True


def check_optional():
    try:
        upgrade_existing()
    except (
        OSError,
        ValueError,
        subprocess.CalledProcessError,
        SystemExit,
        zipfile.BadZipFile,
    ):
        print(
            "Optional RSO upgrade failed. Check the package with setup_rso.py --check.",
            file=sys.stderr,
        )


def main(automatic=False):
    archive = ROOT / "RSOContextAlpha-0.12.0.zip"
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA:
        raise SystemExit("RSO package does not match the expected release.")
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(archive) as z:
            if z.testzip():
                raise SystemExit("Damaged RSO archive.")
            z.extractall(tmp)
        src = Path(tmp) / "RSOContextAlpha-0.12.0"
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import runpy,sys,pathlib; p=pathlib.Path(sys.argv[1]); m=runpy.run_path(str(p/'install.py'));m['check_prerequisites'](); print(len(m['release_files'](p)), 'release files checked')",
                str(src),
            ],
            check=True,
        )
        if not automatic and "--check" in sys.argv:
            return
        if not automatic and input(
            "Install optional RSO beside Relay? [y/N] "
        ).strip().lower() not in (
            "y",
            "yes",
        ):
            return
        subprocess.run(
            [
                sys.executable,
                "-I",
                str(src / "install.py"),
                "--prefix",
                str(ROOT / "optional"),
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
