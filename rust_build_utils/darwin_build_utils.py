from contextlib import contextmanager
from pathlib import Path
from rust_build_utils.rust_utils_config import GLOBAL_CONFIG
from typing import Optional, List, Dict, Iterator
import json
import os
import re
import rust_build_utils.rust_utils as rutils
import shutil
import subprocess


def get_universal_library_distribution_directory(
    project: rutils.Project, target_os: str, debug: bool
) -> Path:
    return (
        Path(project.get_darwin_distribution_dir())
        / target_os
        / ("debug" if debug else "release")
    )


def get_xcframework_path(
    project: rutils.Project, debug: bool, framework_name: str
) -> Path:
    if debug:
        framework_name += "-Debug"

    return Path(project.get_darwin_distribution_dir()) / f"{framework_name}.xcframework"


def _get_load_command_version(
    command_source: str, load_command: str, version_key: str
) -> Optional[str]:
    # Check if this is the right load command
    if f"cmd {load_command}" not in command_source:
        return None

    # Extract the appropriate version property
    if match := re.search(rf"{version_key} (\d+\.\d+)", command_source):
        return match.group(1)
    else:
        assert False, f"'{version_key}' not found in load command '{load_command}'"


def _assert_load_commands(
    load_commands: str, deployment_assert, fetch_max_version: bool = False
) -> None:
    load_command = deployment_assert[0]
    version_key = deployment_assert[1]
    minimum_os = deployment_assert[2]

    # Matches each Load command until the beginning of the next load command or \Z (EOF).
    # re.DOTALL instructs `re` to match newlines for `.`.
    load_command_regex = re.compile(
        r"Load command \d+.*?(?=Load command \d+|\Z)", re.DOTALL
    )

    found_minos_version = False
    max_version = 0.0

    for command_source in re.findall(load_command_regex, load_commands):
        version = _get_load_command_version(command_source, load_command, version_key)

        if version:
            max_version = max(max_version, float(version))
            found_minos_version = True
        if version and not fetch_max_version:
            assert (
                version == minimum_os
            ), f"incorrect {version_key}: {version}, expected {minimum_os}"

    assert (
        found_minos_version
    ), f"minimum version load command not found ({load_command}, {version_key})"

    # For static libraries, we want to fetch the max version of the load command
    if fetch_max_version:
        assert max_version >= float(
            minimum_os
        ), f"max version {max_version} is less than minimum version {minimum_os}"


def assert_version(
    project: rutils.Project,
    config: rutils.CargoConfig,
    packages: rutils.PackageList,
) -> None:
    for _, bins in packages.items():
        for _, binary in bins.items():
            binary_path = project.get_cargo_path(
                config.rust_target, binary, config.debug
            )
            load_commands = rutils.run_command_with_output(
                ["otool", "-l", binary_path], hide_output=True
            )
            deployment_assert = GLOBAL_CONFIG[config.target_os]["archs"][config.arch][
                "deployment_assert"
            ]

            is_static = binary.endswith(".a")

            # ios-sim build has a different deployment assert for static libraries
            if isinstance(deployment_assert, dict):
                deployment_assert = (
                    deployment_assert["static"]
                    if is_static
                    else deployment_assert["all"]
                )
                fetch_max_version = True
            else:
                # Static libraries also bundle prebuilt Rust std objects (e.g. compiler_builtins),
                # which keep the target's default minos regardless of *_DEPLOYMENT_TARGET
                fetch_max_version = is_static

            _assert_load_commands(
                load_commands, deployment_assert, fetch_max_version=fetch_max_version
            )


def lipo(
    project: rutils.Project,
    debug,
    target_os,
    packages: rutils.PackageList,
):
    archs = GLOBAL_CONFIG[target_os]["archs"]
    universal_binary_dist_path = get_universal_library_distribution_directory(
        project, target_os, debug
    )

    for _, bins in packages.items():
        for _, binary in bins.items():
            create_fat_binary(
                project,
                universal_binary_dist_path / binary,
                target_os,
                archs.keys(),
                binary,
                debug,
            )

    for arch in archs:
        dist_path = project.get_distribution_path(target_os, arch, "", debug)

        for _, bins in packages.items():
            for _, binary in bins.items():
                dsym_dir = f"{dist_path}/{binary}.dSYM"
                if os.path.isdir(dsym_dir):
                    dst_dir = f"{universal_binary_dist_path}/{binary}.dSYM/{arch}"
                    os.makedirs(dst_dir, exist_ok=True)
                    shutil.copytree(dsym_dir, dst_dir, dirs_exist_ok=True)

        shutil.rmtree(dist_path)


def create_fat_binary(
    project: rutils.Project,
    output: Path,
    target_os,
    architectures,
    cargo_artifact,
    debug,
) -> None:
    if not os.path.isdir(os.path.dirname(output)):
        os.makedirs(os.path.dirname(output))

    command = ["lipo", "-create"]
    for architecture in architectures:
        command.append(
            project.get_distribution_path(
                target_os, architecture, cargo_artifact, debug
            )
        )

    command.extend(["-output", str(output)])

    rutils.run_command(command)


def _framework_info_plist(framework_name: str, min_os_version: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>en</string>
  <key>CFBundleExecutable</key>
  <string>{framework_name}</string>
  <key>CFBundleIdentifier</key>
  <string>com.nordsec.llt.lib.{framework_name}</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundlePackageType</key>
  <string>FMWK</string>
  <key>CFBundleSignature</key>
  <string>????</string>
  <key>CFBundleVersion</key>
  <string>1.0.0</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0.0</string>
  <key>MinimumOSVersion</key>
  <string>{min_os_version}</string>
</dict>
</plist>
"""


def _framework_modulemap(framework_name: str) -> str:
    return f"""framework module {framework_name} {{
	umbrella "."
	export *
}}
"""


def extract_version(otool_output: str) -> Optional[str]:
    lines = otool_output.split("\n")
    properties = dict()

    for line in lines[1:-1]:
        try:
            key, value = line.split()
            properties[key] = value
        except ValueError:
            continue

    platform_version_min = [
        "LC_VERSION_MIN_MACOSX",
        "LC_VERSION_MIN_IPHONEOS",
        "LC_VERSION_MIN_TVOS",
    ]

    if not properties.get("cmd"):
        return None
    if properties["cmd"] in platform_version_min:
        return properties["version"]
    elif properties["cmd"] == "LC_BUILD_VERSION":
        return properties["minos"]
    else:
        return None


def _min_os_version_for_arch(filename: str, arch: str) -> str:
    vtool_output = subprocess.check_output(
        ["vtool", "-arch", arch, "-show-build", filename]
    ).decode("utf-8")

    # This is pretty nasty extraction of the vtool output, but it does crash
    # nicely with unexpected changes in format.
    # Originally tested against macOS 14.7.4 (23H420)
    version = extract_version(vtool_output)
    if not version:
        raise Exception(
            f"Unable to extract minimum OS version from vtool output: \n'{vtool_output}'"
        )

    return version


def _min_os_version_for_static_library(filename: str, arch: str) -> str:
    otool_output = subprocess.check_output(
        ["otool", "-arch", arch, "-l", filename]
    ).decode("utf-8")

    load_command_regex = re.compile(
        r"Load command \d+.*?(?=Load command \d+|\Z)", re.DOTALL
    )

    versions = []

    for command_source in re.findall(load_command_regex, otool_output):
        version = extract_version(command_source)
        if version:
            versions.append(version)

    if len(versions) == 0:
        raise Exception(f"versions not found for {filename}")

    return str(max(map(float, versions)))


def _min_os_version(filename: str, is_static: bool = False) -> str:
    archs = subprocess.check_output(["lipo", filename, "-archs"]).split()

    arch_min_os_versions = []

    for arch in archs:
        arch_str = arch.decode("utf-8")

        arch_min_os_version = (
            _min_os_version_for_arch(filename, arch_str)
            if not is_static
            else _min_os_version_for_static_library(filename, arch_str)
        )
        arch_min_os_version_components = tuple(map(int, arch_min_os_version.split(".")))
        arch_min_os_versions.append(arch_min_os_version_components)

    # Pick lowest version of any arch
    min_os_version_components = map(str, min(arch_min_os_versions))
    min_os_version = ".".join(min_os_version_components)

    return min_os_version


def create_xcframework(
    project: rutils.Project,
    debug: bool,
    framework_name: str,
    swift_module_name: str,
    headers_directory: Dict[Path, Path],
    library_file_name: str,
    target_os_list: List[str] = rutils.XCFRAMEWORK_TARGET_OSES,
) -> None:
    xcframework_path = get_xcframework_path(project, debug, framework_name)
    if xcframework_path.exists():
        shutil.rmtree(xcframework_path)

    command = ["xcodebuild", "-create-xcframework"]

    for target_os in target_os_list:
        versioned_framework = target_os in ["macos"]

        # Create concrete Framework structure
        framework_path = (
            get_universal_library_distribution_directory(project, target_os, debug)
            / f"{swift_module_name}.framework"
        )
        if framework_path.exists():
            shutil.rmtree(framework_path)

        if versioned_framework:
            framework_inner_path = framework_path / "Versions" / "A"
        else:
            framework_inner_path = framework_path

        framework_inner_path.mkdir(parents=True)

        framework_headers_dir = framework_inner_path / "Headers"
        framework_headers_dir.mkdir()
        framework_modules_dir = framework_inner_path / "Modules"
        framework_modules_dir.mkdir()

        if versioned_framework:
            framework_resources_dir = framework_inner_path / "Resources"
            framework_resources_dir.mkdir()

        dist_dir = get_universal_library_distribution_directory(
            project, target_os, debug
        )

        library_file_path = dist_dir / library_file_name
        if not library_file_path.exists():
            # Search a lib file when the given file name doesn't contain an extension
            if library_file_path.suffix:
                raise FileNotFoundError(
                    f"{library_file_path} not found for {target_os} in {dist_dir}. "
                )

            dylib_path = dist_dir / f"{library_file_name}.dylib"
            static_path = dist_dir / f"{library_file_name}.a"
            if dylib_path.exists() and static_path.exists():
                raise ValueError(
                    "Multiple library types found:",
                    dylib_path,
                    static_path,
                    "Expected only one type.",
                )

            if dylib_path.exists():
                library_file_path = dylib_path
            elif static_path.exists():
                library_file_path = static_path
            else:
                raise FileNotFoundError(
                    f"Library file not found for {target_os} in {dist_dir}. "
                    f"Expected either {dylib_path.name} or {static_path.name}."
                )

        shutil.copyfile(
            library_file_path,
            framework_inner_path / swift_module_name,
            follow_symlinks=False,
        )

        is_static_lib = library_file_path.suffix == ".a"

        # fix @rpath to relative one since the absolute is embedded at this point
        if not is_static_lib:
            if versioned_framework:
                id_dylib = f"@rpath/{swift_module_name}.framework/Versions/A/{swift_module_name}"
            else:
                id_dylib = f"@rpath/{swift_module_name}.framework/{swift_module_name}"

            subprocess.run(
                [
                    "install_name_tool",
                    "-id",
                    id_dylib,
                    framework_inner_path / swift_module_name,
                ],
                check=True,
            )

        # Add headers

        for key, value in headers_directory.items():
            destination = framework_headers_dir / key
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(value, destination)

        # Add modulemap

        with open(framework_modules_dir / "module.modulemap", "w") as modulemap:
            modulemap.write(_framework_modulemap(swift_module_name))

        # Add versioned structure

        if versioned_framework:
            framework_current_symlink = framework_path / "Versions" / "Current"
            os.symlink("A", framework_current_symlink, target_is_directory=True)

            os.symlink(
                "Versions/Current/Headers",
                framework_path / "Headers",
                target_is_directory=True,
            )
            os.symlink(
                "Versions/Current/Modules",
                framework_path / "Modules",
                target_is_directory=True,
            )
            os.symlink(
                "Versions/Current/Resources",
                framework_path / "Resources",
                target_is_directory=True,
            )

            os.symlink(
                f"Versions/Current/{swift_module_name}",
                framework_path / swift_module_name,
            )

        # Generate Info.plist

        if versioned_framework:
            framework_info_plist_path = (
                framework_inner_path / "Resources" / "Info.plist"
            )
        else:
            framework_info_plist_path = framework_inner_path / "Info.plist"

        with open(framework_info_plist_path, "w") as info_plist:
            info_plist.write(
                _framework_info_plist(
                    swift_module_name,
                    _min_os_version(
                        str(framework_inner_path / swift_module_name), is_static_lib
                    ),
                )
            )

        command.extend(["-framework", str(framework_path)])

    command.extend(["-output", str(xcframework_path)])

    rutils.run_command(command)


def get_sdk_path(target_os: str) -> Path:
    sdk = {
        "ios": "iphoneos",
        "ios-sim": "iphonesimulator",
        "macos": "macosx",
        "tvos": "appletvos",
        "tvos-sim": "appletvsimulator",
    }.get(target_os)
    assert sdk, f"unsupported target_os '{target_os}'"
    sdk_path = (
        subprocess.check_output(["xcrun", "--sdk", sdk, "--show-sdk-path"])
        .decode("utf-8")
        .strip()
    )
    return Path(sdk_path)


def set_sdk(config) -> None:
    os.environ["SDKROOT"] = str(get_sdk_path(config.target_os))
    # SDKROOT is set to macos SDKROOT by default, when running ios builds it may fail because of clang
    # targeting macos SDKROOT when compiling ios


def generate_stub_library(header_path: Path) -> str:
    # Dump header file AST
    ast = rutils.run_command_with_output(
        ["clang", "-Xclang", "-ast-dump=json", str(header_path)],
        hide_output=True,
    )
    ast_json = json.loads(ast)

    # Filter out function declarations and extract function names. Discard any
    # function declarations that were included from other files (stdlib.h, etc..).
    function_names: List[str] = [
        cursor["name"]
        for cursor in ast_json["inner"]
        if cursor["kind"] == "FunctionDecl" and not cursor["loc"].get("includedFrom")
    ]

    # Generate stubbed functions that segfault in a predictable way when called
    functions_source = [
        f"""void {function_name}() {{
    printf("FATAL: {function_name}() - attempt to call stubbed IOS simulator function\\n");
    *(volatile int*)0=0;
}}"""
        for function_name in function_names
    ]

    heading = """// THIS FILE IS AUTOMATICALLY GENERATED BY `ci-helper-scripts/rust_build_utils/darwin_build_utils.py`
#include <stdio.h>
"""

    return heading + "\n".join(functions_source)


def _build_shared_stub_library(
    project: rutils.Project, os: str, target_string: str, stub_path: Path, output: Path
) -> None:
    def get_temp_arch_path(arc: str) -> Path:
        return project.get_build_dir() / f"{os}-simulator-stub-{arch}.dylib"

    sdk_path = get_sdk_path(f"{os}-sim")
    arches = ["arm64", "x86_64"]
    for arch in arches:
        rutils.run_command(
            [
                "clang",
                "-shared",
                "-fpic",
                "-x",
                "c",
                "-target",
                f"{arch}" + target_string,
                "-isysroot",
                str(sdk_path),
                str(stub_path),
                "-o",
                str(get_temp_arch_path(arch)),
            ]
        )

    lipo_command: List[str] = ["lipo", "-create"]
    for arch in arches:
        lipo_command.extend([str(get_temp_arch_path(arch))])
    lipo_command.extend(["-output", str(output)])
    rutils.run_command(lipo_command)


def _build_static_stub_library(
    project: rutils.Project, os: str, target_string: str, stub_path: Path, output: Path
) -> None:
    def get_object_path(arc: str) -> Path:
        return project.get_build_dir() / f"{os}-simulator-stub-{arch}.o"

    sdk_path = get_sdk_path(f"{os}-sim")
    arches = ["arm64", "x86_64"]
    for arch in arches:
        rutils.run_command(
            [
                "clang",
                "-x",
                "c",
                "-target",
                f"{arch}" + target_string,
                "-isysroot",
                str(sdk_path),
                "-c",
                str(stub_path),
                "-o",
                str(get_object_path(arch)),
            ]
        )

    libtool_command: List[str] = ["libtool"]
    for arch in arches:
        libtool_command.extend(["-static", str(get_object_path(arch))])
    libtool_command.extend(["-o", str(output)])
    rutils.run_command(libtool_command)


def build_stub_library(
    project: rutils.Project, os: str, stub_path: Path, output: Path
) -> None:
    if os == "ios":
        target_string = "-apple-ios11.0-simulator"
    elif os == "tvos":
        target_string = "-apple-tvos17.0-simulator"
    else:
        raise ValueError(f"Unsupported OS variable: {os}")

    if output.suffix == ".dylib":
        _build_shared_stub_library(project, os, target_string, stub_path, output)
    elif output.suffix == ".a":
        _build_static_stub_library(project, os, target_string, stub_path, output)
    else:
        raise ValueError(f"Unsupported output file type: {output.suffix}")


def build_stub_ios_simulator_libraries(
    project: rutils.Project,
    debug: bool,
    header_path: Path,
    library_file_name: str,
) -> None:
    build_stub_simulator_libraries(
        project,
        "ios",
        debug,
        header_path,
        library_file_name,
    )


def build_stub_tvos_simulator_libraries(
    project: rutils.Project,
    debug: bool,
    header_path: Path,
    library_file_name: str,
) -> None:
    build_stub_simulator_libraries(
        project,
        "tvos",
        debug,
        header_path,
        library_file_name,
    )


def build_stub_simulator_libraries(
    project: rutils.Project,
    os: str,
    debug: bool,
    header_path: Path,
    library_file_name: str,
) -> None:
    stub_source = generate_stub_library(header_path)
    stub_path = project.get_build_dir() / f"{os}-simulator-stub-library.c"
    with open(stub_path, "w") as file:
        file.write(stub_source)

    output_path = (
        get_universal_library_distribution_directory(project, f"{os}-sim", debug)
        / library_file_name
    )
    output_path.resolve().parent.mkdir(parents=True, exist_ok=True)
    build_stub_library(project, os, stub_path, output_path)
