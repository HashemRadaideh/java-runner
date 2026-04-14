from __future__ import annotations

import argparse
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn

R, B, D, Y, G, C = "\033[0m", "\033[1m", "\033[2m", "\033[1;33m", "\033[0;32m", "\033[0;36m"


def log(m):
    print(f"{C}[runner]{R} {m}")


def info(m):
    print(f"{G}[runner]{R} {m}")


def warn(m):
    print(f"{Y}[runner]{R} {m}")


def sep():
    print(f"{D}{'─' * 54}{R}")


def die(m) -> NoReturn:
    print(f"\033[0;31m[runner] ERROR:{R} {m}", file=sys.stderr)
    sys.exit(1)


@dataclass
class RunConfig:
    name: str
    type: str
    main_class: str = ""
    vm_params: str = ""
    alt_jre: str = ""
    alt_jre_enabled: bool = True
    module: str = ""
    envs: dict = field(default_factory=dict)
    before_run: list = field(default_factory=list)
    program_params: str = ""
    working_dir: str = ""
    active_profiles: str = ""
    maven_goals: list = field(default_factory=list)
    maven_working_dir: str = ""
    maven_profiles: list = field(default_factory=list)
    children: list = field(default_factory=list)

    @staticmethod
    def from_file(path: Path) -> RunConfig:
        c = ET.parse(path).getroot()
        c = c.find("configuration") or c

        def opt(name):
            el = c.find(f'option[@name="{name}"]')
            return el.get("value", "") if el is not None else ""

        ctype = c.get("type", "")
        envs = {e.get("name"): e.get("value") for e in c.findall("envs/env")}
        mod_el = c.find("module")
        mod = mod_el.get("name", "") if mod_el is not None else ""
        before = [
            t.get("run_configuration_name", "")
            for t in c.findall('method/option[@name="RunConfigurationTask"]')
            if t.get("enabled", "true") == "true" and t.get("run_configuration_name")
        ]

        cfg = RunConfig(name=c.get("name", ""), type=ctype, envs=envs, before_run=before)

        if ctype in ("SpringBootApplicationConfigurationType", "Application"):
            cfg.main_class = opt("SPRING_BOOT_MAIN_CLASS") or opt("MAIN_CLASS_NAME")
            cfg.vm_params = opt("VM_PARAMETERS")
            cfg.alt_jre = opt("ALTERNATIVE_JRE_PATH")
            cfg.alt_jre_enabled = opt("ALTERNATIVE_JRE_PATH_ENABLED").lower() != "false"
            cfg.module = mod
            cfg.program_params = opt("PROGRAM_PARAMETERS")
            cfg.working_dir = opt("WORKING_DIRECTORY")
            raw = opt("ACTIVE_PROFILES")
            cfg.active_profiles = ",".join(p.strip() for p in raw.split(",") if p.strip())

        elif ctype == "MavenRunConfiguration":
            p = c.find(".//MavenRunnerParameters")
            if p is not None:
                cfg.maven_goals = [
                    o.get("value", "")
                    for o in p.findall('option[@name="goals"]/list/option')
                    if o.get("value", "").strip()
                ]
                wd = p.find('option[@name="workingDirPath"]')
                cfg.maven_working_dir = wd.get("value", "") if wd is not None else ""
                cfg.maven_profiles = [
                    e.get("key")
                    for e in p.findall('option[@name="profilesMap"]/map/entry')
                    if e.get("value", "").lower() == "true"
                ]

        elif ctype == "CompoundRunConfigurationType":
            cfg.children = [ch.get("name", "") for ch in c.findall("toRun")]

        return cfg


def find_project_root() -> Path:
    for d in [Path.cwd(), *Path.cwd().parents]:
        if (d / ".run").is_dir():
            return d
    die("Could not find .run/ — are you inside an IntelliJ project?")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def resolve_java(alias: str) -> str:
    if not alias:
        return "java"
    base = Path(os.environ.get("SDKMAN_DIR", Path.home() / ".sdkman")) / "candidates" / "java"
    exact = base / alias / "bin" / "java"
    if exact.is_file():
        return str(exact)
    for c in sorted(base.iterdir()):
        if alias.lower() in c.name.lower() and (c / "bin" / "java").is_file():
            return str(c / "bin" / "java")
    warn(f"sdkman alias '{alias}' not found — using PATH java")
    return "java"


def make_env(cfg: RunConfig, java_bin: str) -> dict:
    env = {**os.environ, **cfg.envs}
    if java_bin != "java":
        env["JAVA_HOME"] = str(Path(java_bin).parent.parent)
        log(f"JAVA_HOME : {env['JAVA_HOME']}")
    return env


def work_dir(cfg: RunConfig, root: Path) -> Path:
    raw = cfg.working_dir or cfg.maven_working_dir
    if raw:
        p = Path(raw.replace("$PROJECT_DIR$", str(root)))
        return p if p.is_dir() else root
    if cfg.module and (root / cfg.module).is_dir():
        return root / cfg.module
    return root


def jdwp(port: int) -> str:
    return f"-agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=*:{port}"


def debug_banner(port: int):
    print(f"\n{B}{G}╔{'═' * 52}╗")
    print(f"║  DEBUG MODE{' ' * 40}║")
    print(f"╠{'═' * 52}╣{R}")
    print(f"{B}{G}║{R}  JDWP port : {B}{Y}{port}{R}")
    print(f"{B}{G}║{R}  DAP attach: host={B}127.0.0.1{R}  port={B}{Y}{port}{R}")
    print(f"{B}{G}║{R}  Neovim    : :lua require('dap').continue()")
    print(f"{B}{G}╚{'═' * 52}╝{R}\n")


def build_index(configs_dir: Path) -> dict[str, Path]:
    index = {}
    for f in sorted(configs_dir.glob("*.xml")):
        try:
            cfg = RunConfig.from_file(f)
            if cfg.name:
                index[cfg.name] = f
        except ET.ParseError:
            warn(f"Could not parse {f.name} — skipping.")
    return index


LABELS = {
    "SpringBootApplicationConfigurationType": "[Spring Boot]",
    "MavenRunConfiguration": "[Maven      ]",
    "Application": "[App/Java   ]",
    "CompoundRunConfigurationType": "[Compound   ]",
}


def pick_config(configs_dir: Path) -> Path:
    rows = []
    for f in sorted(configs_dir.glob("*.xml")):
        try:
            cfg = RunConfig.from_file(f)
            rows.append(f"{LABELS.get(cfg.type, '[?]'):<14}  {cfg.name:<48}  {f}")
        except ET.ParseError:
            continue
    if not rows:
        die(f"No valid configs in {configs_dir}")

    result = subprocess.run(
        [
            "fzf",
            "--ansi",
            "--prompt=▶ Select config: ",
            "--header=ENTER=run  |  --debug to attach JDWP",
            "--height=60%",
            "--border=rounded",
            "--reverse",
            "--preview=f=$(echo {} | awk '{print $NF}'); cat \"$f\"",
            "--preview-window=right:48%:wrap",
        ],
        input="\n".join(rows),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        die("No config selected.")
    return Path(result.stdout.strip().split()[-1])


def run_before_tasks(cfg: RunConfig, index: dict[str, Path], root: Path):
    for name in cfg.before_run:
        if not (path := index.get(name)):
            warn(f"Before-run '{name}' not found — skipping.")
            continue
        sep()
        log(f"Before-run: {B}{name}{R}")
        sep()
        dispatch(path, index, root, debug=False)


def run_springboot(cfg: RunConfig, root: Path, debug: bool):
    if not cfg.main_class:
        die(f"No main class in '{cfg.name}'")
    java_bin = resolve_java(cfg.alt_jre) if cfg.alt_jre and cfg.alt_jre_enabled else "java"
    env, wd = make_env(cfg, java_bin), work_dir(cfg, root)
    jvm = cfg.vm_params

    if debug:
        port = free_port()
        jvm = f"{jdwp(port)} {jvm}".strip()
        debug_banner(port)

    log(f"Config   : {B}{cfg.name}{R}")
    log(f"Module   : {cfg.module or '<root>'}  |  Profiles: {cfg.active_profiles or '<none>'}")
    log(f"Workdir  : {wd}  |  Env vars: {len(cfg.envs)}\n")

    cmd = [
        "mvn",
        "spring-boot:run",
        *([f"-Dspring-boot.run.profiles={cfg.active_profiles}"] if cfg.active_profiles else []),
        *([f"-Dspring-boot.run.jvmArguments={jvm}"] if jvm else []),
    ]
    info(f"Launching: {' '.join(cmd)}\n")
    os.chdir(wd)
    os.execvpe(cmd[0], cmd, env)


def run_application(cfg: RunConfig, root: Path, debug: bool):
    if not cfg.main_class:
        die(f"No main class in '{cfg.name}'")
    java_bin = resolve_java(cfg.alt_jre) if cfg.alt_jre and cfg.alt_jre_enabled else "java"
    env, wd = make_env(cfg, java_bin), work_dir(cfg, root)

    log("Resolving classpath…")
    cp_file = wd / ".runner-classpath"
    try:
        subprocess.run(
            [
                "mvn",
                "-q",
                "dependency:build-classpath",
                f"-Dmdep.outputFile={cp_file}",
                "-DincludeScope=runtime",
            ],
            cwd=wd,
            env=env,
            check=True,
        )
        classpath = f"{wd}/target/classes:{cp_file.read_text().strip()}"
        cp_file.unlink(missing_ok=True)
    except subprocess.CalledProcessError:
        warn("Classpath resolution failed — using target/*")
        classpath = f"{wd}/target/classes:{wd}/target/*"

    vm = shlex.split(cfg.vm_params) if cfg.vm_params else []
    prog = shlex.split(cfg.program_params) if cfg.program_params else []

    if debug:
        port = free_port()
        vm = [jdwp(port)] + vm
        debug_banner(port)

    log(f"Config   : {B}{cfg.name}{R}")
    log(f"Workdir  : {wd}  |  Env vars: {len(cfg.envs)}\n")

    cmd = [java_bin, *vm, "-cp", classpath, cfg.main_class, *prog]
    info(f"Launching: {' '.join(cmd)}\n")
    os.chdir(wd)
    os.execvpe(cmd[0], cmd, env)


def run_maven(cfg: RunConfig, root: Path, debug: bool):
    if not cfg.maven_goals:
        die(f"No Maven goals in '{cfg.name}'")
    if debug:
        warn("Debug has no effect on Maven build configs.")
    wd = work_dir(cfg, root)
    profiles_arg = [f"-P{','.join(cfg.maven_profiles)}"] if cfg.maven_profiles else []

    log(f"Config  : {B}{cfg.name}{R}")
    log(f"Workdir : {wd}  |  Goals: {' '.join(cfg.maven_goals + profiles_arg)}\n")

    cmd = ["mvn", *cfg.maven_goals, *profiles_arg]
    info(f"Launching: {' '.join(cmd)}\n")
    os.chdir(wd)
    os.execvp(cmd[0], cmd)


def run_compound(cfg: RunConfig, index: dict[str, Path], debug: bool):
    if not cfg.children:
        die(f"Compound '{cfg.name}' has no children.")
    log(f"Compound : {B}{cfg.name}{R}  —  {len(cfg.children)} processes")
    warn("Ctrl+C stops all.\n")

    procs: list[subprocess.Popen] = []
    runner = Path(__file__).resolve()

    def launch(name: str):
        if not (path := index.get(name)):
            warn(f"Child '{name}' not found — skipping.")
            return
        sep()
        log(f"Starting : {B}{name}{R}")
        sep()
        procs.append(
            subprocess.Popen(  # noqa: PLW1510 (or pylint: disable=consider-using-with)
                [sys.executable, str(runner), str(path), *(["--debug"] if debug else [])]
            )
        )

    def stop_all(*_):
        warn("\nStopping all…")
        for p in procs:
            with suppress(ProcessLookupError):
                p.terminate()
        for p in procs:
            p.wait()
        sys.exit(0)

    signal.signal(signal.SIGINT, stop_all)
    signal.signal(signal.SIGTERM, stop_all)

    threads = [threading.Thread(target=launch, args=(n,), daemon=True) for n in cfg.children]
    for t in threads:
        t.start()
        time.sleep(0.4)
    for t in threads:
        t.join()
    for p in procs:
        p.wait()


def dispatch(xml_path: Path, index: dict[str, Path], root: Path, debug: bool):
    try:
        cfg = RunConfig.from_file(xml_path)
    except ET.ParseError as e:
        die(f"Failed to parse {xml_path}: {e}")

    if cfg.type != "CompoundRunConfigurationType":
        run_before_tasks(cfg, index, root)

    match cfg.type:
        case "SpringBootApplicationConfigurationType":
            run_springboot(cfg, root, debug)
        case "Application":
            run_application(cfg, root, debug)
        case "MavenRunConfiguration":
            run_maven(cfg, root, debug)
        case "CompoundRunConfigurationType":
            run_compound(cfg, index, debug)
        case "":
            die(f"Could not detect config type in: {xml_path}")
        case _:
            die(f"Unsupported config type: '{cfg.type}'")


def start():
    for cmd in ("java", "mvn", "fzf"):
        if not shutil.which(cmd):
            die(f"'{cmd}' not found in PATH.")

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("config", nargs="?", type=Path, help="Path to a .xml run config (optional)")
    parser.add_argument(
        "--debug", "-d", action="store_true", help="Attach JDWP on a random free port"
    )
    args = parser.parse_args()

    root = find_project_root()
    configs_dir = root / ".run"
    if not configs_dir.is_dir():
        die(f"No runConfigurations/ found at: {configs_dir}")

    index = build_index(configs_dir)
    xml_file = args.config or pick_config(configs_dir)
    if not xml_file.is_file():
        die(f"File not found: {xml_file}")

    dispatch(xml_file, index, root, args.debug)
