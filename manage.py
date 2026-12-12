import argparse, os, subprocess, sys, uuid
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument(
    "op",
    choices="core up gpu health seed test eval load switch rollout release down clean".split(),
)
parser.add_argument(
    "--config",
    choices=("baseline", "candidate"),
    default=os.getenv("CONFIG", "baseline"),
)
parser.add_argument("--concurrency", type=int, default=4)
a = parser.parse_args()
os.chdir(Path(__file__).resolve().parent)
os.environ["CONFIG"] = a.config
if os.name == "nt":
    os.environ["UV_CACHE_DIR"] = r"D:\uv-cache"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


shared = Path("shared.local.yml").exists()


def dc(*args, **kwargs):
    files = ["-f", "compose.yml"]
    if shared:
        files += ["-f", "shared.local.yml"]
    return run("docker", "compose", *files, *args, **kwargs)


def api(name, *args, **kwargs):
    return dc("exec", "-T", "api", "python", "src/" + name + ".py", *args, **kwargs)


def switch(cfg):
    os.environ["CONFIG"] = cfg
    dc("up", "-d", "--no-deps", "--force-recreate", "api")
    api("cli", "health")


if a.op in ("core", "up", "gpu"):
    run(sys.executable, "init.py")
    run(
        "uv",
        "pip",
        "install",
        "--target",
        ".deps",
        "--python-platform",
        "x86_64-unknown-linux-gnu",
        "--python-version",
        "3.12",
        "-r",
        "requirements.txt",
        "--only-binary",
        ":all:",
    )
    dc("build", "api")
    dc("up", "-d", "--wait", "db", "domain", "api")
    api("indexer")
    if a.op != "core" and not shared:
        dc("--profile", "gpu", "up", "-d", "model")
elif a.op == "health":
    api("cli", "health")
elif a.op == "seed":
    api("indexer")
elif a.op in ("test", "release"):
    run(sys.executable, "tools/validate_data.py")
    api("test_app")
    if a.op == "release":
        run(sys.executable, "score.py", "--gate")
elif a.op in ("eval", "load"):
    api("bench", a.op, a.config, str(a.concurrency))
elif a.op == "switch":
    switch(a.config)
elif a.op == "rollout":
    space = "test-" + uuid.uuid4().hex
    rows = []
    for i, cfg in enumerate(["baseline", "candidate", "baseline", a.config]):
        switch(cfg)
        rows.append(api("rollout", space, cfg, str(i), capture_output=True).stdout)
    Path("results/rollout.jsonl").write_bytes(b"".join(rows))
elif a.op in ("down", "clean"):
    dc("--profile", "gpu", "down", *(["-v"] if a.op == "clean" else []))
