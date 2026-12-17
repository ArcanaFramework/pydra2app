import sys
import logging
import shutil
from pathlib import Path
import json
import typing as ty
import re
from collections import defaultdict
from importlib import import_module
from traceback import format_exc
import tempfile
from copy import copy
import attrs
import click
import yaml
import docker
import docker.errors
from pydra.compose.base import Task as TaskBase
from frametree.core.serialize import (
    package_from_module,
    pydra_asdict,
    ClassResolver,
)
from frametree.core.packaging import submodules
import pydra2app
from pydra2app.core import __version__
from pydra2app.core.image import Metapackage, App, BuildOptions
from pydra2app.core.utils import (
    DOCKER_HUB,
)
from pydra2app.core.command import entrypoint_opts
from pydra2app.core import PACKAGE_NAME
from pydra2app.core.exceptions import Pydra2AppBuildError, Pydra2AppReleaseError
from pydra2app.core.release import plan_release, ReleaseStatus

logger = logging.getLogger("pydra2app")


# Matches PEP 440 comparison operators that can appear in a
# "<package-name><op><version>" CLI argument, e.g. "pydra>=1.0a9"
PIP_VER_SPLIT_RE = re.compile(r"(>=|<=|==|~=|!=|===|>|<)")


def split_pip_versions(packages: ty.List[str]) -> ty.Dict[str, ty.Optional[str]]:
    """Split a list of "<package-name>[<op><version>]" strings (as accepted by
    the `--packages-pip`/`--packages-system`/`--packages-conda` CLI options)
    into a dict mapping package name to version specifier, preserving the
    comparison operator (e.g. "pydra>=1.0a9" -> {"pydra": ">=1.0a9"}) rather
    than just the version number, which would always be interpreted as an
    exact pin downstream"""
    dct: ty.Dict[str, ty.Optional[str]] = {}
    for p in packages:
        name, operator, version = (
            PIP_VER_SPLIT_RE.split(p, maxsplit=1)
            if PIP_VER_SPLIT_RE.search(p)
            else (p, "", None)
        )
        dct[name] = operator + version if version is not None else None
    return dct


def build_option_params(options_cls: ty.Type[BuildOptions]) -> ty.List[click.Option]:
    """Creates a command-line option for each field of a target's build options, a
    '--<name>/--no-<name>' flag for boolean fields and a '--<name> <value>' option
    otherwise, with the help text taken from the "help" metadata of the field"""
    attrs.resolve_types(options_cls)
    params = []
    for field in attrs.fields(options_cls):
        opt_name = field.name.replace("_", "-")
        help = field.metadata.get("help")
        if field.type is bool:
            params.append(
                click.Option(
                    [f"--{opt_name}/--no-{opt_name}", field.name],
                    default=field.default,
                    show_default=True,
                    help=help,
                )
            )
        else:
            params.append(
                click.Option(
                    [f"--{opt_name}", field.name],
                    type=field.type if field.type in (int, float, str) else str,
                    default=field.default,
                    show_default=True,
                    help=help,
                )
            )
    return params


def build_option_flags(
    options_cls: ty.Type[BuildOptions],
) -> ty.Callable[[ty.Callable[..., ty.Any]], ty.Callable[..., ty.Any]]:
    """Decorator that adds the command-line options of a target's build options (see
    `build_option_params`) to a click command, to be collected into the options
    object with `pop_build_options`"""

    def decorator(f: ty.Callable[..., ty.Any]) -> ty.Callable[..., ty.Any]:
        for param in reversed(build_option_params(options_cls)):
            click.decorators._param_memo(f, param)
        return f

    return decorator


def pop_build_options(
    options_cls: ty.Type[BuildOptions], kwargs: ty.Dict[str, ty.Any]
) -> BuildOptions:
    """Pops the values of the build options added by `build_option_flags` out of the
    keyword arguments of a click command and creates the build options from them"""
    values = {f.name: kwargs.pop(f.name) for f in attrs.fields(options_cls)}
    try:
        return options_cls(**values)
    except (ValueError, TypeError) as e:
        # attrs validators raise TypeErrors with the message as the first argument
        raise click.UsageError(str(e.args[0] if e.args else e)) from e


# Define the base CLI entrypoint
@click.group()
@click.version_option(version=__version__)
def cli() -> None:
    """Base command line group, installed as "pydra2app"."""
    return None


@cli.command(
    name="plan-builds",
    help="""Inspect specs and report which container images require a new build.

TARGET is the App type to inspect, such as 'xnat' or 'common:App'.

SPEC_PATH is a specification file or a directory containing specifications.
""",
)
@click.argument("target", type=str)
@click.argument("spec_path", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--spec",
    "selected_specs",
    multiple=True,
    help=(
        "Only inspect this spec, relative to a SPEC_PATH directory. The .yaml or .yml "
        "suffix may be omitted. Repeat to inspect multiple selected specs."
    ),
)
@click.option(
    "--registry",
    default=DOCKER_HUB,
    help="The Docker registry containing published pipeline images",
)
@click.option(
    "--spec-root",
    type=click.Path(path_type=Path, exists=True),
    default=None,
    help="The root path specs are relative to; inferred from SPEC_PATH by default",
)
@click.option("--loglevel", default="warning", help="The level to display logs at")
@click.option(
    "--access-token",
    type=str,
    default=None,
    help="An access token for the Docker registry",
    envvar="P2A_ACCESS_TOKEN",
)
def plan_builds(
    target: str,
    spec_path: Path,
    selected_specs: ty.Sequence[str],
    registry: str,
    spec_root: ty.Optional[Path],
    loglevel: str,
    access_token: ty.Optional[str],
) -> None:
    logging.basicConfig(level=getattr(logging, loglevel.upper()))

    spec_path = spec_path.resolve()
    if spec_root is None:
        spec_root = spec_path.parent if spec_path.is_dir() else spec_path.parent.parent
    else:
        spec_root = spec_root.resolve()

    paths_to_load = [spec_path]
    if selected_specs:
        if not spec_path.is_dir():
            raise click.UsageError(
                "--spec can only be used when SPEC_PATH is a directory"
            )
        paths_to_load = []
        selection_root = spec_path.resolve()
        for selected_spec in selected_specs:
            relative_path = Path(selected_spec)
            if relative_path.is_absolute() or ".." in relative_path.parts:
                raise click.BadParameter(
                    f"{selected_spec!r} must be relative to SPEC_PATH",
                    param_hint="--spec",
                )
            candidates = (
                [relative_path]
                if relative_path.suffix in (".yaml", ".yml")
                else [
                    relative_path.with_suffix(".yaml"),
                    relative_path.with_suffix(".yml"),
                ]
            )
            matches = [
                spec_path / candidate
                for candidate in candidates
                if (spec_path / candidate).is_file()
            ]
            if not matches:
                raise click.BadParameter(
                    f"Could not find selected spec {selected_spec!r} under SPEC_PATH",
                    param_hint="--spec",
                )
            if len(matches) > 1:
                raise click.BadParameter(
                    f"Selected spec {selected_spec!r} matches both .yaml and .yml files",
                    param_hint="--spec",
                )
            selected_path = matches[0].resolve()
            try:
                selected_path.relative_to(selection_root)
            except ValueError:
                raise click.BadParameter(
                    f"{selected_spec!r} resolves outside SPEC_PATH",
                    param_hint="--spec",
                ) from None
            paths_to_load.append(selected_path)
        paths_to_load = sorted(set(paths_to_load))

    target_cls: ty.Type[App] = ClassResolver(App, package=PACKAGE_NAME)(target)
    image_specs = [
        image_spec
        for path_to_load in paths_to_load
        for image_spec in target_cls.load_tree(
            path_to_load,
            root_dir=spec_root,
            allow_deferred=True,
            registry=registry,
            access_token=access_token,
        )
    ]

    planned: ty.Dict[str, ty.List[str]] = {
        ReleaseStatus.BUILD.value: [],
        ReleaseStatus.UNCHANGED.value: [],
    }
    invalid: ty.List[str] = []
    for image_spec in image_specs:
        try:
            decision = plan_release(image_spec)
        except Pydra2AppBuildError as e:
            raise click.ClickException(str(e)) from e
        if spec_path.is_file():
            spec_name = spec_path.stem
        else:
            spec_name = (
                image_spec.loaded_from.relative_to(spec_path.absolute())
                .with_suffix("")
                .as_posix()
            )
        if decision.status is ReleaseStatus.INVALID:
            assert decision.reason is not None
            invalid.append(decision.reason)
        else:
            planned[decision.status.value].append(spec_name)

    if invalid:
        raise click.ClickException("\n".join(sorted(invalid)))

    for specs in planned.values():
        specs.sort()
    click.echo(json.dumps(planned, indent=2))


@cli.group(
    name="make",
    help="""Construct and build docker images containing pipelines to be run on data
stored in a data repository or structure (e.g. XNAT Container Service Pipeline)

TARGET is the platform to build the images for, the options of which can be listed
with 'pydra2app make <target> --help'
""",
    subcommand_metavar="TARGET SPEC_PATH [ARGS]...",
)
def make() -> None:
    return None


MAKE_TARGET_HELP = """Construct and build docker images containing pipelines to be run
{description}

SPEC_PATH is the file system path to the specification to build, or directory
containing multiple specifications
"""


def make_target_command(
    target_cls: ty.Type[App], name: str, description: str
) -> click.Command:
    """Creates the 'pydra2app make <target>' command for a target, which takes the
    options shared by all targets and the build options of the target

    Parameters
    ----------
    target_cls : type[App]
        the App subclass of the target
    name : str
        the name of the target subcommand
    description : str
        the end of the first sentence of the help, describing where the pipelines run,
        e.g. "in the XNAT container service"

    Returns
    -------
    click.Command
        the command, to be added to the `make` group
    """
    shared_params = [copy(p) for p in MAKE_SHARED_PARAMS]
    target_params: ty.List[click.Parameter] = list(
        build_option_params(target_cls.BUILD_OPTIONS)
    )
    shared_names = {p.name for p in shared_params}
    clashes = [p.name for p in target_params if p.name in shared_names]
    if clashes:
        raise RuntimeError(
            f"Build options of {target_cls} clash with the options of all targets: "
            f"{clashes}"
        )

    def callback(**kwargs: ty.Any) -> None:
        build_options = pop_build_options(target_cls.BUILD_OPTIONS, kwargs)
        _make(target_cls=target_cls, build_options=build_options, **kwargs)

    return click.Command(
        name,
        params=shared_params + target_params,
        callback=callback,
        help=MAKE_TARGET_HELP.format(description=description),
        short_help=f"Build images of pipelines to be run {description}",
    )


@click.argument("spec_path", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--registry",
    default=DOCKER_HUB,
    help="The Docker registry to deploy the pipeline to",
)
@click.option(
    "--build-dir",
    default=None,
    type=click.Path(path_type=Path),
    help=(
        "Specify the directory to build the Docker image in. "
        "Defaults to `.build` in the directory containing the "
        "YAML specification"
    ),
)
@click.option(
    "--release",
    default=None,
    nargs=2,
    metavar="<release-name> <release-version>",
    type=str,
    help=("Name of the release for the package as a whole (i.e. for all pipelines)"),
)
@click.option(
    "--tag-latest/--dont-tag-latest",
    default=False,
    type=bool,
    help='whether to tag the release as the "latest" or not',
)
@click.option(
    "--save-manifest",
    default=None,
    type=click.Path(writable=True),
    help="File path at which to save the build manifest",
)
@click.option(
    "--logfile",
    default=None,
    type=click.Path(path_type=Path),
    help="Log output to file instead of stdout",
)
@click.option("--loglevel", default="info", help="The level to display logs at")
@click.option(
    "--use-local-packages/--dont-use-local-packages",
    type=bool,
    default=False,
    help=(
        "Use locally installed Python packages, instead of pulling "
        "them down from PyPI"
    ),
)
@click.option(
    "--install-extras",
    "install_extras_str",
    type=str,
    default=None,
    help=(
        "Install extras to use when installing Pydra2App inside the "
        "container image. Typically only used in tests to provide "
        "'test' extra"
    ),
)
@click.option(
    "--for-localhost/--not-for-localhost",
    type=bool,  # FIXME: This should be replaced with option to set XNAT CS IP address
    default=False,
    help=(
        "Build the image so that it can be run in Pydra2App's test "
        "configuration (only for internal use)"
    ),
)
@click.option(
    "--raise-errors/--log-errors",
    type=bool,
    default=False,
    help=("Raise exceptions instead of logging failures"),
)
@click.option(
    "--generate-only/--build",
    type=bool,
    default=False,
    help="Just create the build directory and dockerfile",
)
@click.option(
    "--license",
    type=(str, click.Path(exists=True, path_type=Path)),
    default=(),
    nargs=2,
    metavar="<license-name> <path-to-license-file>",
    multiple=True,
    help=(
        "Licenses provided at build time to be stored in the image (instead of "
        "downloaded at runtime)"
    ),
)
@click.option(
    "--license-to-download",
    type=str,
    default=(),
    multiple=True,
    help=(
        "Specify licenses that are not provided at runtime and instead downloaded "
        "from the data store at runtime in order to satisfy their conditions"
    ),
)
@click.option(
    "--check-registry/--dont-check-registry",
    type=bool,
    default=None,
    help=(
        "Check the registry to see if an existing image with the "
        "same tag is present, and if so whether the specification "
        "matches (and can be skipped) or not (raise an error)"
    ),
)
@click.option(
    "--push/--dont-push",
    type=bool,
    default=False,
    help=("push built images to registry"),
)
@click.option(
    "--clean-up/--dont-clean-up",
    type=bool,
    default=False,
    help=("Remove built images after they are pushed to the registry"),
)
@click.option(
    "--spec-root",
    type=click.Path(path_type=Path, exists=True),
    default=None,
    help=("The root path to consider the specs to be relative to, defaults to CWD"),
)
@click.option(
    "--source-package",
    "-s",
    type=click.Path(path_type=Path, exists=True),
    multiple=True,
    default=(),
    help=(
        "Path to a local Python package to be included in the image. Needs to have a "
        "package definition that can be built into a source distribution and the name of "
        "the directory needs to match that of the package to be installed. Multiple "
        "packages can be specified by repeating the option."
    ),
)
@click.option(
    "--export-file",
    "-e",
    "export_files",
    type=str,
    nargs=2,
    multiple=True,
    default=(),
    metavar="<internal-dir> <external-dir>",
    help=(
        "Path to be exported from the Docker build directory for convenience. Multiple "
        "files can be specified by repeating the option."
    ),
)
@click.option(
    "--resource",
    type=str,
    nargs=2,
    multiple=True,
    default=(),
    metavar="<name> <path>",
    help=(
        "Supply resources to be copied into the image, the name should match up with "
        "the name of a resource within the spec"
    ),
)
@click.option(
    "--resources-dir",
    type=click.Path(path_type=Path, exists=True),
    metavar="<path>",
    default=None,
    help=(
        "A directory containing resources to be copied into the image, the names of the "
        "sub-directories within the resources dir should match up with "
        "the name of a resource within the spec"
    ),
)
@click.option(
    "--stream-logs/--no-stream-logs",
    type=bool,
    default=None,
    help=(
        "Stream the build logs to stdout as they are generated. "
        "Defaults to True if the log-level <= info"
    ),
)
@click.option(
    "--docker-user",
    type=str,
    default=None,
    help=(
        "The user to run the container as. If not specified, the container will run as "
        "the root user. This is useful for running the container in a non-privileged "
        "environment where root access is not available"
    ),
    envvar="P2A_DOCKER_USER",
)
@click.option(
    "--access-token",
    type=str,
    default=None,
    help=(
        "An access token to use when connecting to the Docker registry. "
        "If not provided, the default Docker configuration will be used"
    ),
    envvar="P2A_ACCESS_TOKEN",
)
def _make(
    target_cls: ty.Type[App],
    build_options: BuildOptions,
    spec_path: Path,
    registry: str,
    release: ty.Optional[ty.Tuple[str, str]],
    tag_latest: bool,
    save_manifest: ty.Optional[Path],
    logfile: Path,
    loglevel: str,
    build_dir: Path,
    use_local_packages: bool,
    install_extras_str: str,
    raise_errors: bool,
    generate_only: bool,
    for_localhost: bool,
    license: ty.List[ty.Tuple[str, Path]],
    license_to_download: ty.List[str],
    check_registry: ty.Optional[bool],
    push: bool,
    clean_up: bool,
    resource: ty.List[ty.Tuple[str, str]],
    resources_dir: ty.Optional[Path],
    spec_root: Path,
    source_package: ty.Sequence[Path],
    export_files: ty.Sequence[ty.Tuple[Path, Path]],
    stream_logs: ty.Optional[bool],
    docker_user: ty.Optional[str],
    access_token: ty.Optional[str],
) -> None:

    if check_registry is None:
        check_registry = push

    if isinstance(spec_path, bytes):  # FIXME: This shouldn't be necessary
        spec_path = Path(spec_path.decode("utf-8"))
    if isinstance(build_dir, bytes):  # FIXME: This shouldn't be necessary
        build_dir = Path(build_dir.decode("utf-8"))

    resources: ty.List[ty.Tuple[str, Path]] = []
    for rname, rpath_str in resource:
        rpath = Path(rpath_str)
        if not rpath.exists():
            raise ValueError(
                f"Resource path {str(rpath)!r} provided to {rname!r} does not exist"
            )
        resources.append((rname, rpath))

    if tag_latest and not release:
        raise ValueError("'--tag-latest' flag requires '--release'")

    if spec_root is None:
        if spec_path.is_file():
            spec_root = spec_path.parent.parent
        else:
            spec_root = spec_path.parent
        logger.info(
            "`--spec-root` was not explicitly provided so assuming it is the parent '%s'",
            str(spec_root),
        )

    path_parts = spec_path.relative_to(spec_root).parts

    if spec_path.is_file() and len(path_parts) < 2:
        raise ValueError(
            f"Spec paths ({spec_path}) must be placed within (a) nested director(y|ies) "
            "from the spec root. The top-level nested directory will be interpreted as "
            "the name of the Docker package and subsequent directories will be used to "
            "qualify the image name with '.' separated prefixes"
        )

    package_name = path_parts[0]

    if build_dir is None:
        if spec_path.is_file():
            build_dir = spec_path.parent / (".build-" + spec_path.stem)
        else:
            build_dir = spec_path / ".build"

    if not build_dir.exists():
        build_dir.mkdir()

    install_extras: ty.List[str] = (
        install_extras_str.split(",") if install_extras_str else []
    )

    logging.basicConfig(filename=logfile, level=getattr(logging, loglevel.upper()))

    temp_dir = tempfile.mkdtemp()

    dc = docker.from_env()

    if docker_user is not None:
        if access_token is None:
            raise ValueError(
                "If you specify a user, you must also provide an access token to log "
                "in to the registry"
            )

        dc.login(
            username=docker_user,  # e.g. your GitHub username
            password=access_token,  # must have correct scopes: write:packages
            registry=registry,  # e.g. ghcr.io
        )

    license_paths = {}
    for lic_name, lic_src in license:
        if isinstance(lic_src, bytes):  # FIXME: This shouldn't be necessary
            lic_src = Path(lic_src.decode("utf-8"))
        license_paths[lic_name] = lic_src

    # Load image specifications from YAML files stored in directory tree

    # Don't error if the modules the task, data stores, data types, etc...
    # aren't present in the build environment
    # FIXME: need to test for this
    image_specs: ty.List[App] = target_cls.load_tree(
        spec_path,
        root_dir=spec_root,
        allow_deferred=True,
        registry=registry,
        license_paths=license_paths,
        licenses_to_download=set(license_to_download),
        source_packages=source_package,
        access_token=access_token,
    )

    # Check the target registry to see a) if the images with the same tag
    # already exists and b) whether it was built with the same specs

    errors = False
    manifest: ty.Dict[str, ty.Any] = {}
    if release or save_manifest:
        manifest = {
            "package": package_name,
            "images": [],
        }
        if release:
            manifest["release"] = ":".join(release)

    for image_spec in image_specs:
        image_reference = image_spec.reference
        if check_registry:
            decision = plan_release(image_spec)
            if decision.status is ReleaseStatus.UNCHANGED:
                logger.info(
                    "Skipping '%s' build as identical image already exists in registry '%s'",
                    image_reference,
                    f"{image_spec.path}:{decision.published_version}",
                )
                continue
            if decision.status is ReleaseStatus.INVALID:
                assert decision.reason is not None
                raise Pydra2AppReleaseError(decision.reason)

        spec_build_dir = (
            build_dir / image_spec.loaded_from.relative_to(spec_path.absolute())
        ).with_suffix("")
        if spec_build_dir.exists():
            shutil.rmtree(spec_build_dir)
        spec_build_dir.mkdir(parents=True)
        try:
            image_spec.make(
                build_dir=spec_build_dir,
                for_localhost=for_localhost,
                use_local_packages=use_local_packages,
                generate_only=generate_only,
                resources=resources,
                resources_dir=resources_dir,
                pydra2app_install_extras=install_extras,
                no_cache=clean_up,
                stream_logs=stream_logs,
                reference=image_reference,
                build_options=build_options,
            )
        except Exception:
            if raise_errors:
                raise
            logger.error(
                "Could not build %s pipeline:\n%s", image_reference, format_exc()
            )
            errors = True
            continue
        else:
            click.echo(image_reference)
            logger.info("Successfully built %s pipeline", image_reference)

        if push:
            try:
                dc.api.push(image_reference)
            except Exception:
                if raise_errors:
                    raise
                logger.error(
                    "Could not push '%s':\n\n%s", image_reference, format_exc()
                )
                errors = True
            else:
                logger.info("Successfully pushed '%s' to registry", image_reference)
        if clean_up:

            def remove_image_and_containers(image_ref: str) -> None:
                logger.info(
                    "Removing '%s' image and associated containers to free up disk space "
                    "as '--clean-up' is set",
                    image_ref,
                )
                for container in dc.containers.list(filters={"ancestor": image_ref}):
                    container.stop()
                    container.remove()
                dc.images.remove(image_ref, force=True)
                result = dc.containers.prune()
                dc.images.prune(filters={"dangling": False})
                logger.info(
                    "Removed '%s' image and associated containers and freed up %s of disk space ",
                    image_ref,
                    result["SpaceReclaimed"],
                )

            remove_image_and_containers(image_reference)
            remove_image_and_containers(image_spec.base_image.reference)

        if release or save_manifest:
            path, tag = image_reference.split(":")
            manifest["images"].append(
                {
                    "name": path,
                    "version": tag,
                }
            )
    if release:
        metapkg = Metapackage(
            name=release[0],
            version=release[1],
            org=package_name,
            manifest=manifest,
        )
        metapkg.make(use_local_packages=use_local_packages)
        if push:
            try:
                dc.api.push(metapkg.reference)
            except Exception:
                if raise_errors:
                    raise
                logger.error(
                    "Could not push release metapackage '%s':\n\n%s",
                    metapkg.reference,
                    format_exc(),
                )
                errors = True
            else:
                logger.info(
                    "Successfully pushed release metapackage '%s' to registry",
                    metapkg.reference,
                )

            if tag_latest:
                # Also push release to "latest" tag
                image = dc.images.get(metapkg.reference)
                latest_tag = metapkg.path + ":latest"
                image.tag(latest_tag)

                try:
                    dc.api.push(latest_tag)
                except Exception:
                    if raise_errors:
                        raise
                    logger.error(
                        "Could not push latest tag for release metapackage '%s':\n\n%s",
                        metapkg.path,
                        format_exc(),
                    )
                    errors = True
                else:
                    logger.info(
                        (
                            "Successfully pushed latest tag for release metapackage '%s' "
                            "to registry"
                        ),
                        metapkg.path,
                    )
        if save_manifest:
            with open(save_manifest, "w") as f:
                json.dump(manifest, f, indent="    ")

    for src_path, dest_path in export_files:
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        full_src_path = build_dir / src_path
        if not full_src_path.exists():
            logger.warning(
                "Could not find file '%s' to export from build directory", full_src_path
            )
            continue
        if full_src_path.is_dir():
            shutil.copytree(full_src_path, dest_path)
        else:
            shutil.copy(full_src_path, dest_path)

    shutil.rmtree(temp_dir)
    if errors:
        sys.exit(1)


# The options of 'pydra2app make <target>' shared by all targets, which are attached to
# the `_make` implementation by their decorators
MAKE_SHARED_PARAMS: ty.List[click.Parameter] = list(
    reversed(_make.__click_params__)  # type: ignore[attr-defined]
)


make.add_command(
    make_target_command(App, "common", "on any platform (i.e. generic apps)"),
)


@cli.command(
    name="list-images",
    help="""Walk through the specification paths and list tags of the images
that will be build from them.

SPEC_ROOT is the file system path to the specification to build, or directory
containing multiple specifications

DOCKER_ORG is the Docker organisation the images should belong to""",
)
@click.argument("spec_root", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--registry",
    default=None,
    help="The Docker registry to deploy the pipeline to",
)
def list_images(spec_root: Path, registry: str) -> None:
    if isinstance(spec_root, bytes):  # FIXME: This shouldn't be necessary
        spec_root = Path(spec_root.decode("utf-8"))

    for image_spec in App.load_tree(spec_root, registry=registry, allow_deferred=True):
        click.echo(image_spec.reference)


@cli.command(
    name="make-docs",
    help="""Build docs for one or more yaml wrappers

SPEC_ROOT is the path of a YAML spec file or directory containing one or more such files.

The generated documentation will be saved to OUTPUT.
""",
)
@click.argument("spec_path", type=click.Path(exists=True, path_type=Path))
@click.argument("output", type=click.Path(path_type=Path))
@click.option(
    "--registry",
    default=DOCKER_HUB,
    help="The Docker registry to deploy the pipeline to",
)
@click.option("--flatten/--no-flatten", default=False)
@click.option("--loglevel", default="warning", help="The level to display logs at")
@click.option(
    "--default-axes",
    default=None,
    help=(
        "The default axes to assume if it isn't explicitly stated in the command, "
        "can be either the full path to the class, e.g. mypackage.axes:MyAxes, or the "
        "name of module within the frametree.axes subpackage, e.g. 'medimage'"
    ),
)
@click.option(
    "--spec-root",
    type=click.Path(path_type=Path),
    default=None,
    help=("The root path to consider the specs to be relative to, defaults to CWD"),
)
def make_docs(
    spec_path: Path,
    output: Path,
    registry: str,
    flatten: bool,
    loglevel: str,
    default_axes: ty.Optional[str],
    spec_root: Path,
) -> None:
    # # FIXME: Workaround for click 7.x, which improperly handles path_type
    # if type(spec_path) is bytes:
    #     spec_path = Path(spec_path.decode("utf-8"))
    # if type(output) is bytes:
    #     output = Path(output.decode("utf-8"))

    logging.basicConfig(level=getattr(logging, loglevel.upper()))

    output.mkdir(parents=True, exist_ok=True)

    if default_axes:
        if ":" in default_axes:
            default_axes = ClassResolver.fromstr(default_axes)
        else:
            try:
                mod = import_module(f"frametree.axes.{default_axes}")
            except ModuleNotFoundError as e:
                raise ValueError(
                    f"Could not find frametree.axes.{default_axes} module, does the "
                    f"'frametree-axes-{default_axes}' package need to be installed?"
                ) from e
            default_axes = getattr(mod, "Axes")

    image_specs = App.load_tree(
        spec_path,
        registry=registry,
        root_dir=spec_root,
        allow_deferred=True,
        default_axes=default_axes,
    )

    for image_spec in image_specs:
        image_spec.autodoc(output, flatten=flatten)
        logging.info("Successfully created docs for %s", image_spec.path)


@cli.command(
    name="required-packages",
    help="""Detect the Python packages required to run the
specified workflows and return them and their versions""",
)
@click.argument("task_locations", nargs=-1)
def required_packages(task_locations: ty.List[str]) -> None:
    required_modules: ty.Set[str] = set()
    for task_location in task_locations:
        workflow = ClassResolver(
            TaskBase, alternative_types=[ty.Callable], package=PACKAGE_NAME
        )(task_location)
        pydra_asdict(workflow, required_modules)

    for pkg in package_from_module(required_modules):
        click.echo(f"{pkg.key}=={pkg.version}")


@cli.command(
    name="inspect-docker-exec", help="""Extract the executable from a Docker image"""
)
@click.argument("image_tag", type=str)
def inspect_docker_exec(image_tag: str) -> None:
    """Pulls a given Docker image tag and inspects the image to get its
    entrypoint/cmd

    IMAGE_TAG is the tag of the Docker image to inspect"""
    dc = docker.from_env()

    dc.images.pull(image_tag)

    image_attrs = dc.api.inspect_image(image_tag)["Config"]

    executable = image_attrs["Entrypoint"]
    if executable is None:
        executable = image_attrs["Cmd"]

    click.echo(executable)


@cli.command(
    help="""Displays the changelogs found in the release manifest of a deployment build

MANIFEST_JSON is a JSON file containing a list of container images built in the release
and the commands present in them"""
)
@click.argument("manifest_json", type=click.File())
@click.argument("images", nargs=-1)
def changelog(manifest_json: ty.TextIO, images: ty.List[str]) -> None:
    manifest = json.load(manifest_json)

    for entry in manifest["images"]:
        click.echo(
            f"{entry['name']} [{entry['version']}] changes "
            f"from {entry['previous_version']}:\n{entry['changelog']}"
        )


@cli.command(
    name="pipeline-entrypoint",
    help="""Loads/creates a dataset, then applies and launches a pipeline
in a single command. To be used within the command configuration of an XNAT
Container Service ready Docker image.

ADDRESS string containing the nickname of the data store, the ID of the
dataset (e.g. XNAT project ID or file-system directory) and the dataset's name
in the format <store-nickname>//<dataset-id>[@<dataset-name>]

""",
)
@click.argument("address")
@entrypoint_opts.data_columns  # type: ignore[untyped-decorator]
@entrypoint_opts.parameterisation  # type: ignore[untyped-decorator]
@entrypoint_opts.execution  # type: ignore[untyped-decorator]
@entrypoint_opts.dataset_config  # type: ignore[untyped-decorator]
@entrypoint_opts.debugging  # type: ignore[untyped-decorator]
def pipeline_entrypoint(
    address: str,
    spec_path: Path,
    command: ty.Optional[str],
    **kwargs: ty.Any,
) -> None:
    image_spec = App.load(spec_path)

    image_spec.command(command).execute(
        address,
        **kwargs,
    )


@cli.group()
def ext() -> None:
    """Command-line group for extension hooks"""
    return None


@cli.command(
    name="bootstrap",
    help="""Generate a YAML specification file for a Pydra2App App""",
)
@click.argument("output_file", type=click.Path(path_type=Path))
@click.option("--title", "-t", type=str, default=None, help="The title of the image")
@click.option(
    "--docs-url",
    type=str,
    default="https://place-holder.url",
    help="URL explaining the tool/workflow that is being wrapped into an app",
)
@click.option(
    "--registry",
    type=str,
    default="docker.io",
    help="The Docker registry of the image",
)
@click.option(
    "--description",
    type=str,
    default=None,
    help="A longer form description of the tool/workflow implemented in the pipeline",
)
@click.option(
    "--author",
    "authors",
    nargs=2,
    multiple=True,
    type=str,
    metavar="<name> <email>",
    help="The name of the author of the image",
)
@click.option(
    "--base-image",
    type=str,
    nargs=2,
    multiple=True,
    metavar="<attr> <value>",
    help=(
        "Set one of the attributes of the base-image, e.g. '--base-image name debian', "
        "'--base-image package_manager apt', '--base-image tag focal', "
        "'--base-image conda_env base', or '--base-image python /usr/bin/python3.7'"
    ),
)
@click.option(
    "--version", "-v", type=str, default="0.1", help="The version of the image"
)
@click.option(
    "--command-task",
    type=str,
    default=None,
    help="The module/name of the task class to add as a command or definition string",
)
@click.option(
    "--packages-pip",
    type=str,
    multiple=True,
    metavar="<package-name>[==<version>]",
    help="Packages to install via pip",
)
@click.option(
    "--packages-system",
    type=str,
    multiple=True,
    metavar="<package-name>[==<version>]",
    help="Packages to install via the system package manager",
)
@click.option(
    "--packages-neurodocker",
    type=str,
    multiple=True,
    metavar="<package-name>[==<version>]",
    help="Packages to install via NeuroDocker",
)
@click.option(
    "--packages-conda",
    type=str,
    multiple=True,
    metavar="<package-name>[==<version>]",
    help="Packages to install via Conda",
)
@click.option(
    "--command-source",
    "command_sources",
    type=str,
    multiple=True,
    help=(
        "Inputs that are to be pulled from the data store (as opposed to parameters/configuration)."
        "Attributes are comma-separated "
        "name/value pairs, e.g. 'datatype=str,help='compression level'"
    ),
)
@click.option(
    "--command-sink",
    "command_sinks",
    type=str,
    multiple=True,
    help=(
        "Outputs that are to be pushed to the data store (omitted outputs will be discarded)."
        "Attributes are comma-separated name/value pairs, e.g. 'datatype=str,help='compression level'"
    ),
)
@click.option(
    "--command-configuration",
    type=str,
    multiple=True,
    nargs=2,
    metavar="<name> <value>",
    help="Command configuration value",
)
@click.option(
    "--frequency",
    type=str,
    default="medimage/session",
    help=(
        "The level in the data tree that the pipeline will operate on, e.g. "
        '"medimage/session" designates that the pipeline runs on "sessions" '
        'as opposed to "subjects"'
    ),
)
@click.option(
    "--license",
    "licenses",
    nargs=4,
    multiple=True,
    type=str,
    metavar="<license-name> <path-to-license-file> <info-url> <description>",
    help=(
        "Licenses that are required at runtime within the image. The name is used to "
        "refer to the license, when providing a license file at build time or alternatively "
        "installing the license in the data store. The path to the license file is where the "
        "license will be installed within the image. The info URL is where the details of the "
        "license can be found and where it can be acquired from. The description gives a brief "
        "description of the license and what it is required for"
    ),
)
@click.option(
    "--name",
    type=str,
    default="your-command",
    help="The name of the command",
)
def bootstrap(
    output_file: str,
    title: str,
    docs_url: str,
    registry: str,
    authors: ty.List[ty.Tuple[str, str]],
    base_image: ty.List[ty.Tuple[str, str]],
    version: str,
    description: str,
    command_task: str,
    packages_pip: ty.List[str],
    packages_system: ty.List[str],
    packages_neurodocker: ty.List[str],
    packages_conda: ty.List[str],
    command_sources: ty.List[str],
    command_sinks: ty.List[str],
    command_configuration: ty.List[ty.Tuple[str, str]],
    frequency: str,
    licenses: ty.List[ty.Tuple[str, str, str, str]],
    name: str,
) -> None:

    # Make the output directory if it doesn't exist
    Path(output_file).parent.mkdir(parents=True, exist_ok=True)

    def unwrap_fields(
        fields: ty.List[ty.Tuple[str, str]],
    ) -> ty.Dict[str, ty.Dict[str, ty.Any]]:
        fields_dict = {}
        for field_name, attrs_str in fields:
            attrs = [re.split(r"(?<!\\)=", a) for a in re.split(r"(?<!\\),", attrs_str)]
            unwrap_attrs = defaultdict(dict)
            for name, value in attrs:
                try:
                    value = int(value)
                except ValueError:
                    try:
                        value = float(value)
                    except ValueError:
                        pass
                if "." in name:
                    parts = name.split(".")
                    dct = unwrap_attrs[parts[0]]
                    for part in parts[1:-1]:
                        dct = dct[part]
                    dct[parts[-1]] = value
                else:
                    unwrap_attrs[name] = value
            unwrap_attrs["help"] = ""
            fields_dict[field_name] = dict(unwrap_attrs)
        return fields_dict

    task: ty.Union[str, ty.Dict[str, ty.Any]] = command_task

    if match := re.match(r"(\w+)::(.*)", command_task):
        task_type, executor = match.groups()
        task_mod = import_module(f"pydra.compose.{task_type}")
        executor_name = task_mod.Task._executor_name
        task = {
            "type": task_type,
            executor_name: executor,
        }

    spec = {
        "schema_version": App.SCHEMA_VERSION,
        "title": title,
        "version": version,
        "registry": registry,
        "docs": {
            "description": description,
            "info_url": docs_url,
        },
        "authors": [{"name": a[0], "email": a[1]} for a in authors],
        "base_image": dict(base_image),
        "packages": {
            "pip": split_pip_versions(packages_pip),
            "system": split_pip_versions(packages_system),
            "neurodocker": split_pip_versions(packages_neurodocker),
            "conda": split_pip_versions(packages_conda),
        },
        "commands": {
            name: {
                "task": task,
                "operates_on": frequency,
                "sources": list(command_sources),
                "sinks": list(command_sinks),
                "configuration": dict(command_configuration),
            }
        },
        "licenses": {
            lc[0]: {"destination": lc[1], "info_url": lc[2], "description": lc[3]}
            for lc in licenses
        },
    }

    with open(output_file, "w") as f:
        yaml.dump(spec, f)


# Ensure that all sub-packages under CLI are loaded so they are added to the
# base command
extensions = list(submodules(pydra2app, subpkg="cli"))


if __name__ == "__main__":
    make(sys.argv[1:])
