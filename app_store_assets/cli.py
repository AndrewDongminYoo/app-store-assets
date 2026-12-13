"""Read-only offline doctor, plan and public metadata diff."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from .metadata import metadata_diff, resolve_changelogs
from .planning import check_asset_inventory, doctor_assets, local_context, make_plan
from .profiles import target_identity
from .records import inventory, read_json, safe_path
from .snapshots import validate_snapshot


def nonempty_path(value):
    if not value:
        raise argparse.ArgumentTypeError("expected a non-empty path")
    return value


def parser():
    project = argparse.ArgumentParser(add_help=False)
    project.add_argument(
        "--root", default=".", help="project root (default: current directory)"
    )
    project.add_argument(
        "--profile",
        default="store-upload.json",
        help="profile relative to the project root (default: store-upload.json)",
    )
    project.add_argument("--target", required=True, help="target name in the profile")

    p = argparse.ArgumentParser(prog="python3 -B -m app_store_assets", description=__doc__)
    commands = p.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "doctor",
        parents=[project],
        help="check local project inputs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='From the runtime checkout:\n  %(prog)s --root "$APP_ROOT" --target ios-production',
    )
    plan = commands.add_parser(
        "plan",
        parents=[project],
        help="produce a read-only plan",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='From the runtime checkout:\n  %(prog)s --root "$APP_ROOT" --target ios-production --operation metadata',
    )
    plan.add_argument(
        "--operation", choices=("binary", "metadata", "images"), default="binary"
    )
    plan.add_argument("--dry-run", action="store_true", help="request an offline plan")
    diff = commands.add_parser(
        "diff",
        parents=[project],
        help="compare public metadata records",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='From the runtime checkout:\n  %(prog)s --root "$APP_ROOT" --target ios-production --before before.json --after after.json',
    )
    diff.add_argument(
        "--before",
        required=True,
        metavar="PATH",
        type=nonempty_path,
        help="original metadata record or snapshot manifest",
    )
    diff.add_argument(
        "--after",
        required=True,
        metavar="PATH",
        type=nonempty_path,
        help="updated metadata record or snapshot manifest",
    )
    return p


def command_first(argv):
    if not argv or not argv[0].startswith("-"):
        return argv

    # Find the command after legacy leading options without mistaking an option's
    # value for the command. The command parser validates the original options.
    prefix = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    prefix.add_argument(
        "--root", "--profile", "--target", "--operation", "--before", "--after"
    )
    prefix.add_argument("--dry-run", action="store_true")
    prefix.add_argument("command", nargs="?")
    prefix.add_argument("rest", nargs=argparse.REMAINDER)
    try:
        args, unknown = prefix.parse_known_args(argv)
    except argparse.ArgumentError:
        return argv
    if unknown or args.command is None:
        return argv

    command_index = len(argv) - len(args.rest) - 1
    leading = argv[:command_index]
    if leading and leading[-1] == "--":
        leading = leading[:-1]
    return [args.command, *leading, *args.rest]


def check_captures(captures):
    from .records import file_digest

    for path, sha in captures.items():
        if file_digest(path) != sha:
            raise ValueError("parsed public input changed before result")


def metadata_input(root, name, target, captures=None):
    captures = {} if captures is None else captures
    path = safe_path(root, name)
    content_root = root
    record = read_json(path, captures)
    if isinstance(record, dict) and record.get("type") == "snapshot":
        if path.name != "manifest.json":
            raise ValueError("snapshot input must name manifest.json")
        record = validate_snapshot(path.parent, captures)["record"]
        content_root = path.parent
    record = resolve_changelogs(
        root, record, target, captures, content_root=content_root
    )
    check_captures(captures)
    return record


def main(argv=None):
    args = parser().parse_args(command_first(sys.argv[1:] if argv is None else argv))
    try:
        root = Path(args.root).resolve()
        captures = {}
        profile, target, runtime = local_context(
            root, args.profile, args.target, captures
        )
        identity = target_identity(target)
        if args.command == "doctor":
            paths = [args.profile, *target["inputs"]]
            asset_directories = []
            requested_files = set()
            requested_directories = set()
            if "version_source" in target:
                paths.append(target["version_source"]["file"])
            if target.get("assets"):
                asset_directories = doctor_assets(root, target, captures)
                paths.extend(asset_directories)
                paths.extend(path.relative_to(root).as_posix() for path in captures)
                requested = set(paths)
                for name in requested:
                    path = safe_path(root, name)
                    if path.is_file():
                        requested_files.add(name)
                    elif path.is_dir():
                        requested_directories.add(name)
                    else:
                        raise ValueError(
                            "missing bound input or unsupported input type"
                        )
                paths = [
                    name
                    for name in sorted(requested)
                    if not any(
                        parent.as_posix() in requested for parent in Path(name).parents
                    )
                ]
            result = {
                "runtime": runtime,
                "target": identity,
                "inputs": inventory(root, paths),
                "effects": [],
                "remote_verified": False,
                "authenticated_account_verified": False,
                "account_id_declared": "account_id" in target,
            }
            if not requested_files.issubset(result["inputs"]):
                raise ValueError("missing bound input after inventory")
            if any(
                not safe_path(root, name).is_dir() for name in requested_directories
            ):
                raise ValueError("missing bound input directory after inventory")
            for path, sha in captures.items():
                if result["inputs"].get(path.relative_to(root).as_posix()) != sha:
                    raise ValueError(
                        "doctor inventory differs from parsed input capture"
                    )
            for directory in asset_directories:
                check_asset_inventory(root, directory, result["inputs"], captures)
        elif args.command == "plan":
            result = make_plan(root, args.profile, args.target, args.operation)
        else:
            before = metadata_input(root, args.before, identity, captures)
            after = metadata_input(root, args.after, identity, captures)
            result = metadata_diff(before, after)
        check_captures(captures)
        print(json.dumps(result, sort_keys=True, ensure_ascii=False))
        return 0
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        RecursionError,
        subprocess.SubprocessError,
    ) as error:
        print(str(error), file=sys.stderr)
        return 2
