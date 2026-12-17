from __future__ import annotations

import logging
import re
import shlex
import shutil
import typing as ty
import warnings
from contextlib import contextmanager
from copy import deepcopy
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import Self

import attrs
import toml
import yaml
from fileformats.core import DataType
from frametree.core.axes import Axes
from frametree.core.exceptions import FrametreeCannotSerializeDynamicDefinitionError
from frametree.core.serialize import ClassResolver, ObjectConverter, ObjectListConverter
from neurodocker.reproenv import DockerRenderer
from pydra.utils.typing import is_optional

from pydra2app.core import __version__
from pydra2app.core.utils import is_relative_to

from ..command.base import ContainerCommand
from ..command.components import datatype_label
from .base import P2AImage
from .components import (
    ContainerAuthor,
    Docs,
    License,
    PublicationMetadata,
    PipPackage,
)

logger = logging.getLogger("pydra2app")


@contextmanager
def _fallback_to_str(permit: bool) -> ty.Generator[None]:
    """Permits classes that can't be resolved in the current environment to be left as
    strings (i.e. `ClassResolver.FALLBACK_TO_STR`) if `permit` is True, restoring the
    previous setting on exit, so that it can be safely nested"""
    fallback = ClassResolver.FALLBACK_TO_STR
    previous = fallback.permit
    fallback.permit = previous or permit
    try:
        yield
    finally:
        fallback.permit = previous


def commands_converter(klass: type[ContainerCommand]) -> ty.Any:
    """Converter for the `commands` field of an app, which creates the commands with a
    back-reference to the app they belong to, so that it is already set when their
    tasks are loaded (see `App.can_defer_task`)

    Parameters
    ----------
    klass : type[ContainerCommand]
        the command class to create
    """
    object_converter = ObjectListConverter(klass)

    def convert(value: ty.Any, self_: "App") -> ty.List[ContainerCommand]:
        if value is None:
            return object_converter(value)  # type: ignore[no-any-return]
        # `_create_object` adds the keyword arguments to the dicts it is passed, so they
        # are copied to avoid writing the name and the back-reference to the app into
        # the caller's spec
        def copy(item: ty.Any) -> ty.Any:
            return dict(item) if isinstance(item, dict) else item

        with _fallback_to_str(self_.allow_deferred):
            if isinstance(value, dict):
                return [
                    object_converter._create_object(copy(item), name=name, image=self_)
                    for name, item in value.items()
                ]
            return [
                object_converter._create_object(copy(item), image=self_)
                for item in value
            ]

    return attrs.Converter(convert, takes_self=True)  # type: ignore[call-overload]


@attrs.define(frozen=True, kw_only=True)
class BuildOptions:
    """Options that change how an app is built for a particular deployment target
    (e.g. which features of the target platform it makes use of), rather than what the
    app does, so they are kept out of the (target-neutral) spec and passed as options
    of `pydra2app make <target>` instead.

    Targets that support build options subclass this class, adding a field for each
    option, with its help text in the "help" metadata of the field, and set it as the
    `BUILD_OPTIONS` class attribute of their `App` subclass. A '--<name>/--no-<name>'
    flag is added to `pydra2app make <target>` for boolean fields, and a
    '--<name> <value>' option for others. The generic app has none.
    """

    def to_cli_args(self) -> ty.List[str]:
        """The command-line arguments that set the options that differ from their
        defaults, e.g. for passing them on to commands run within the image

        Returns
        -------
        list[str]
            the command-line arguments
        """
        args = []
        for field in attrs.fields(type(self)):
            value = getattr(self, field.name)
            if value == field.default:
                continue
            opt_name = field.name.replace("_", "-")
            if isinstance(value, bool):
                args.append(f"--{opt_name}" if value else f"--no-{opt_name}")
            else:
                args.extend([f"--{opt_name}", shlex.quote(str(value))])
        return args


@attrs.define(kw_only=True)
class App(P2AImage):
    """A container image that contains a command with specific inputs and outputs to run.

    Parameters
    ----------
    name : str
        a name of the app to be used in naming of packages/images
    title : str
        a single line description of the app to be exposed in UIs
    version : str
        version of the package/build of the app
    org : str
        the organisation the image will be tagged within
    base_image : BaseImage, optional
        the base image to build from
    packages : Packages, optional
        the package manager used to install system packages (should match OS on base image)
    registry : str, optional
        the container registry the image is to be installed at
    authors : list[ContainerAuthor]
        list of authors of the package
    command : ContainerCommand
        description of the command that is to be run within the image
    license : str, optional
        licence identifier covering the published pipeline material
    required_licenses : list[License], optional
        specification of licenses required by the commands in the container. Each dict
        should contain the 'name' of the license and the 'destination' it should be
        installed inside the container.
    docs : Docs
        information for automatically generated documentation
    publication : PublicationMetadata, optional
        whether this is an XNAT wrapper around upstream software or an AIS-developed
        pipeline, with the upstream work identified for wrappers
    loaded_from : Path
        the file the spec was loaded from, if applicable
    allow_deferred : bool
        whether the tasks of commands that can't be loaded in the current environment
        can be deferred to be loaded within the image instead (see `can_defer_task`).
        Only appropriate where the image is being built or documented, rather than run
    """

    SUBPACKAGE = "deploy"
    # The options of `pydra2app make <target>` that configure how the images are built
    # for the target, overridden in the App subclasses of targets that take any
    BUILD_OPTIONS = BuildOptions

    title: str
    license: ty.Optional[str] = attrs.field(
        default=None,
        validator=attrs.validators.optional(
            attrs.validators.matches_re(r"[A-Za-z0-9][A-Za-z0-9.+-]*")
        ),
    )
    authors: ty.List[ContainerAuthor] = attrs.field(
        converter=ObjectListConverter(ContainerAuthor),  # type: ignore[misc]
        metadata={"serializer": ObjectListConverter.asdict},
    )
    licenses: ty.List[License] = attrs.field(
        factory=list,
        converter=ObjectListConverter(License),  # type: ignore[misc]
        metadata={"serializer": ObjectListConverter.asdict},
    )
    docs: Docs = attrs.field(converter=ObjectConverter(Docs))  # type: ignore[misc]
    publication: ty.Optional[PublicationMetadata] = attrs.field(
        default=None,
        converter=attrs.converters.optional(ObjectConverter(PublicationMetadata)),
    )
    # defined before `commands` so that it is set when their tasks are loaded
    allow_deferred: bool = attrs.field(
        default=False, metadata={"asdict": False}, eq=False, hash=False
    )
    commands: ty.List[ContainerCommand] = attrs.field(
        converter=commands_converter(ContainerCommand),  # type: ignore[misc]
    )
    loaded_from: Path = attrs.field(
        default=None, metadata={"asdict": False}, eq=False, hash=False
    )
    pydra2app_version: str = __version__

    @property
    def required_licenses(self) -> ty.List[License]:
        """Runtime licences; retain the internal name for existing Python callers."""
        return self.licenses

    def asdict(self) -> ty.Dict[str, ty.Any]:
        result = super().asdict()
        if "licenses" in result:
            result["required_licenses"] = result.pop("licenses")
        return result

    @commands.validator
    def _validate_commands(
        self,
        attribute: attrs.Attribute[ty.List[ContainerCommand]],
        commands: ty.List[ContainerCommand],
    ) -> None:
        if not commands:
            raise ValueError("At least one command must be defined within that app")

    def can_defer_task(self, error: Exception) -> bool:
        """Whether a command's task that raised `error` when it was loaded on the build
        host can be deferred to be loaded within the image instead, where everything
        the task needs is expected to be present.

        Parameters
        ----------
        error : Exception
            the error raised when the task was loaded

        Returns
        -------
        bool
            whether the task can be deferred
        """
        if not self.allow_deferred:
            error.add_note(
                "Deferring the loading of tasks to within the image isn't enabled for "
                "this app (see `allow_deferred`)"
            )
            return False
        if isinstance(error, FileNotFoundError):
            # only paths provided by the image's resources will be there. Relative paths
            # aren't accepted, as what they refer to within the image would depend on
            # the working directory the task is run in
            if error.filename is None:
                return False
            missing = PurePosixPath(error.filename)
            if missing.is_absolute() and any(
                missing.is_relative_to(PurePosixPath(p)) for p in self.resource_paths
            ):
                return True
            error.add_note(
                f"'{missing}' doesn't exist on this host, so to be loaded within the "
                "image instead it would need to be an absolute path within one of the "
                "image's resources: "
                + (", ".join(f"'{p}'" for p in self.resource_paths) or "<none>")
            )
            return False
        # The modules a task needs can't be reliably matched to the packages that will
        # be installed in the image, so missing ones are assumed to be provided by it.
        # Other import errors (e.g. "cannot import name") mean the module was found but
        # is broken or incompatible, which the image won't fix
        return isinstance(error, ModuleNotFoundError)

    def command(self, name: ty.Optional[str] = None) -> ContainerCommand:
        if name is None:
            command = self.commands[0]  # Default to the first command
        else:
            try:
                command = next(c for c in self.commands if c.name == name)
            except StopIteration:
                raise KeyError(f"No command with name '{name}' found")
        return command

    def add_entrypoint(self, dockerfile: DockerRenderer, build_dir: Path) -> None:
        dockerfile.entrypoint(
            self.activate_conda() + ["pydra2app", "pipeline-entrypoint"]
        )

    def construct_dockerfile(
        self,
        build_dir: Path,
        use_local_packages: bool = False,
        pypi_fallback: bool = False,
        pydra2app_install_extras: ty.Sequence[str] = (),
        resources: ty.Optional[ty.Dict[str, Path]] = None,
        resources_dir: ty.Optional[Path] = None,
        **kwargs: ty.Any,
    ) -> DockerRenderer:
        """Constructs a dockerfile that wraps a with dependencies

        Parameters
        ----------
        build_dir : Path
            Path to the directory the Dockerfile will be written into copy any local
            files to
        **kwargs
            Passed onto the P2AImage.construct_dockerfile() method

        Returns
        -------
        DockerRenderer
            Neurodocker Docker renderer to construct dockerfile from
        """

        dockerfile = super().construct_dockerfile(
            build_dir=build_dir,
            use_local_packages=use_local_packages,
            pypi_fallback=pypi_fallback,
            pydra2app_install_extras=pydra2app_install_extras,
            resources=resources,
            resources_dir=resources_dir,
            **kwargs,
        )

        self.install_licenses(
            dockerfile,
            build_dir,
        )

        self.make_work_dir(dockerfile)

        self.add_entrypoint(dockerfile, build_dir)

        return dockerfile

    def install_licenses(
        self,
        dockerfile: DockerRenderer,
        build_dir: Path,
    ) -> None:
        """Generate Neurodocker instructions to install licenses within the container
        image

        Parameters
        ----------
        dockerfile : DockerRenderer
            the neurodocker renderer to append the install instructions to
        build_dir : Path
            path to build dir
        """
        # Copy licenses into build directory
        license_build_dir = build_dir / "licenses"
        license_build_dir.mkdir()
        for lic in self.licenses:
            if lic.store_in_image:
                if lic.source:
                    build_path = license_build_dir / lic.name
                    shutil.copyfile(lic.source, build_path)
                    dockerfile.copy(
                        source=[str(build_path.relative_to(build_dir))],
                        destination=str(lic.destination),
                    )
                else:
                    logger.warning(
                        "License file for '%s' was not provided, will attempt to download "
                        "from '%s' dataset-level column or site-wide license dataset at "
                        "runtime",
                        lic.name,
                        lic.column_path(lic.name),
                    )

    def make_work_dir(self, dockerfile: DockerRenderer) -> None:
        """Creates the internal work directory for the container and permissives sets
        permissions"""
        dockerfile.run("mkdir -p /wl")
        dockerfile.run("chmod 777 /wl")

    @classmethod
    def load(  # type: ignore[override]
        cls,
        yml: ty.Union[Path, ty.Dict[str, ty.Any]],
        root_dir: ty.Optional[Path] = None,
        license_paths: ty.Optional[ty.Dict[str, Path]] = None,
        licenses_to_download: ty.Optional[ty.Set[str]] = None,
        default_axes: ty.Optional[ty.Type[Axes]] = None,
        source_packages: ty.Sequence[Path] = (),
        allow_deferred: bool = False,
        **kwargs: ty.Any,
    ) -> Self:
        """Loads a deploy-build specification from a YAML file

        Parameters
        ----------
        yml : Path or dict
            path to the YAML file to load or loaded dictionary
        root_dir : Path, optional
            path to the root directory from which a tree of specs are being loaded from.
            The name of the root directory is taken to be the organisation the image
            belongs to, and all nested directories above the YAML file will be joined by
            '.' and prepended to the name of the loaded spec.
        license_paths : dict[str, Path], optional
            Licenses that are provided at build time to be included in the image.
        licenses_to_download : set[str], optional
            Licenses that are to be downloaded at runtime. If `license_paths` is not
            None (i.e. how to access required licenses are to be specified) then required
            licenses that are not in license_paths need to be explicitly listed in
            `licenses_to_download` otherwise an error is raised
        default_axes : type[Axes]
            the default data space to assume when one isn't explicitly defined
        source_packages : Sequence[Path]
            Paths to source packages to include in the image, will be used to determine
            the local version of the package to install
        allow_deferred : bool
            whether classes and tasks that can't be loaded in the current environment
            (e.g. their packages aren't installed, or they refer to paths that are only
            present within the image) can be deferred to be loaded within the image
            instead. Appropriate where the image is being built or documented, rather
            than run. See `App.can_defer_task`
        **kwargs
            additional keyword arguments that override/augment the values loaded from
            the spec file

        Returns
        -------
        Self
            The loaded spec object
        """

        if isinstance(yml, str):
            yml = Path(yml)
        if root_dir is None:
            root_dir = Path.cwd()
        if isinstance(yml, Path):
            yml_dict = cls._load_yaml(yml)
            if not isinstance(yml_dict, dict):
                raise ValueError(f"{yml!r} didn't contain a dict!")
            if is_relative_to(yml, root_dir):
                rel_parts = yml.relative_to(root_dir).parent.parts + (yml.stem,)
                if "name" not in yml_dict:
                    yml_dict["name"] = ".".join(rel_parts[1:])

                if "org" not in yml_dict:
                    yml_dict["org"] = rel_parts[0]
            else:
                yml_dict["name"] = yml.stem

            yml_dict["loaded_from"] = yml.absolute()
        else:
            yml_dict = yml

        yml_dict.pop("type", None)  # Remove "type" from dict if present

        # Override/augment loaded values from spec
        yml_dict.update(kwargs)

        source_spec = None
        if isinstance(yml, Path):
            source_spec = deepcopy(yml_dict)
            source_spec.pop("loaded_from", None)
            source_spec.pop("access_token", None)

        if "licenses" in yml_dict and "required_licenses" in yml_dict:
            raise ValueError("Specify only 'required_licenses', not both licence keys")
        if "required_licenses" in yml_dict:
            yml_dict["licenses"] = yml_dict.pop("required_licenses")
        elif "licenses" in yml_dict:
            warnings.warn(
                "'licenses' is deprecated; use 'required_licenses' instead",
                DeprecationWarning,
                stacklevel=2,
            )

        # If data-space is not defined, default to `default_axes`
        commands = yml_dict["commands"]
        if isinstance(commands, dict):
            commands = commands.values()
        with _fallback_to_str(allow_deferred):
            for cmd in commands:
                if (
                    "operates_on" in cmd
                    and re.match(r"^\w+$", cmd["operates_on"])
                    and default_axes
                ):
                    cmd["operates_on"] = default_axes[cmd["operates_on"]]
                if (
                    isinstance(cmd["task"], dict)
                    and cmd["task"].get("type") == "python"
                ):
                    cmd["task"]["function"] = ClassResolver.fromstr(
                        cmd["task"]["function"]
                    )
            image = cls(
                source_spec=source_spec,
                allow_deferred=allow_deferred,
                **yml_dict,
            )

        # Replace any pip packages with local source packages
        for source_package in source_packages:
            pyproject_toml = source_package / "pyproject.toml"
            package_name = None
            if pyproject_toml.exists():
                config = toml.load(pyproject_toml)
                package_name = config.get("project", {}).get("name")
            if package_name is None:
                package_name = source_package.name
            new_pip_pkg = None
            for pip_pkg in image.packages.pip:
                if pip_pkg.name == package_name:
                    new_pip_pkg = PipPackage(
                        name=package_name,
                        file_path=str(source_package),
                        extras=pip_pkg.extras,
                    )
                    image.packages.pip.remove(pip_pkg)
                    image.packages.pip.append(new_pip_pkg)
                    break
            else:
                logger.warning(
                    "Could not find package %s in the pip packages of the "
                    "image spec, omitting from build. Found packages: %s",
                    package_name,
                    ", ".join(str(p) for p in image.packages.pip),
                )

        # Explicitly override directive in loaded spec to store license in the image

        if license_paths is not None:
            for lic in image.licenses:
                if licenses_to_download and lic.name in licenses_to_download:
                    lic.store_in_image = False
                if lic.store_in_image:
                    try:
                        lic.source = license_paths[lic.name]
                    except KeyError:
                        raise RuntimeError(
                            f"{lic.name} license has not been provided when it is "
                            "specified to be stored in the image"
                        )

        return image

    @classmethod
    def load_tree(
        cls, spec_path: Path, root_dir: ty.Optional[Path] = None, **kwargs: ty.Any
    ) -> ty.List[Self]:
        """Walk the given directory structure and load all specs found within it

        Parameters
        ----------
        spec_path : Path
            Path to spec or directory tree containing specs of the pipelines to build
        root_dir : Path
            path to the base of the spec directory
        """
        spec_path = Path(spec_path)
        if root_dir is None:
            if spec_path.is_file():
                raise ValueError(
                    "If a single file is provided, the root_dir must be specified"
                )
            logger.info("No root directory specified, using the spec directory")
            root_dir = spec_path
        root_dir = Path(root_dir)
        if spec_path.is_file():
            return [cls.load(spec_path, root_dir=root_dir, **kwargs)]
        specs = []
        for path in chain(spec_path.rglob("*.yml"), spec_path.rglob("*.yaml")):
            relative_path = path.relative_to(spec_path)
            if not any(p.startswith(".") for p in relative_path.parts):
                logging.info("Found container image specification file '%s'", path)
                specs.append(cls.load(path, root_dir=root_dir, **kwargs))

        return specs

    def autodoc(self, doc_dir: Path, flatten: bool) -> None:
        header = {
            "title": self.name,
            "weight": 10,
        }

        if self.org is None:
            raise ValueError(
                f"Organisation must be defined to generate documentation from App spec: {self}"
            )

        if self.loaded_from:
            header["source_file"] = str(self.loaded_from)

        if flatten:
            out_dir = doc_dir
        else:
            assert isinstance(doc_dir, Path)

            out_dir = doc_dir / self.org

            assert doc_dir in out_dir.parents or out_dir == doc_dir

            out_dir.mkdir(parents=True, exist_ok=True)

        with open(f"{out_dir}/{self.name}.md", "w") as f:
            f.write("---\n")
            yaml.dump(header, f)
            f.write("\n---\n\n")

            f.write("## Package Info\n")
            tbl_info = MarkdownTable(f, "Key", "Value")
            tbl_info.write_row("Name", self.name)
            tbl_info.write_row("Title", self.title)
            tbl_info.write_row("Version", str(self.version))
            tbl_info.write_row("Base image", escaped_md(self.base_image.reference))
            tbl_info.write_row(
                "Maintainer", f"{self.authors[0].name} ({self.authors[0].email})"
            )
            tbl_info.write_row("Info URL", self.docs.info_url)

            for known_issue in self.docs.known_issues:
                tbl_info.write_row(
                    "Known issues",
                    (
                        known_issue.description + f" ({known_issue.url})"
                        if known_issue.url
                        else ""
                    ),
                )

            desc = self.docs.description or self.title
            f.write(f"\n{desc}\n\n")

            if self.licenses:
                f.write("### Required licenses\n")

                tbl_lic = MarkdownTable(f, "Name", "URL", "Description")
                for lic in self.licenses:
                    tbl_lic.write_row(
                        lic.name,
                        escaped_md(lic.info_url),
                        lic.description.strip(),
                    )

                f.write("\n")

            f.write("## Commands\n")

            for command in self.commands:

                tbl_cmd = MarkdownTable(f, "Key", "Value")

                # if command.configuration is not None:
                #     config = command.configuration
                #     # configuration keys are variable depending on the workflow class
                if command.deferred:
                    # command.task is either the original unresolved reference
                    # string, or a placeholder class standing in for a task whose
                    # own type couldn't be resolved -- neither is a real,
                    # importable address ClassResolver.tostr can serialise.
                    class_address = (
                        command.task
                        if isinstance(command.task, str)
                        else command.task.__name__
                    )
                else:
                    try:
                        class_address = ClassResolver.tostr(command.task)
                    except FrametreeCannotSerializeDynamicDefinitionError:
                        class_address = command.task.__name__
                tbl_cmd.write_row("Task", class_address)
                freq_name = (
                    command.operates_on.name
                    if not isinstance(command.operates_on, str)
                    else re.match(r".*\[(\w+)\]", command.operates_on).group(1)
                )
                tbl_cmd.write_row("Operates on", freq_name)

                if command.deferred:
                    # command.sources/.sinks/.parameters hold whatever raw
                    # definitions (if any) were given in the command's own YAML,
                    # not objects matched against the task's fields (see
                    # `deferred_definitions`) -- there isn't enough here to build
                    # the tables below.
                    f.write(
                        "Inputs, outputs and parameters could not be introspected "
                        "in this environment (the task's package isn't installed "
                        "here); see the docs generated from within the built "
                        "image.\n\n"
                    )
                else:
                    f.write("#### Inputs\n")
                    tbl_inputs = MarkdownTable(
                        f,
                        "Name",
                        "Data-type(s)",
                        "Required",
                        "Description",
                    )
                    for src in command.sources:
                        tbl_inputs.write_row(
                            escaped_md(src.name),
                            self._data_format_html(src.type),
                            "Y" if src.mandatory else "N",
                            src.help,
                        )
                    f.write("\n")

                    f.write("#### Outputs\n")
                    tbl_outputs = MarkdownTable(
                        f,
                        "Name",
                        "Data-type(s)",
                        "Always generated",
                        "Description",
                    )
                    for sink in command.sinks:
                        tbl_outputs.write_row(
                            escaped_md(sink.name),
                            self._data_format_html(sink.type),
                            "Y" if not is_optional(sink.type) else "N",
                            sink.help,
                        )
                    f.write("\n")

                    if command.parameters is not None:
                        f.write("#### Parameters\n")
                        tbl_params = MarkdownTable(
                            f, "Name", "Data-type(s)", "Default", "Description"
                        )
                        for param in command.parameters:
                            tbl_params.write_row(
                                escaped_md(param.name),
                                self._data_format_html(param.type),
                                escaped_md(
                                    param.default if not param.mandatory else "-"
                                ),
                                param.help,
                            )
                        f.write("\n")

    # @classmethod
    # def load_in_image(cls, spec_path: Path = IN_DOCKER_SPEC_PATH):
    #     yml_dct = cls._load_yaml(spec_path)
    #     klass = ClassResolver(cls)(yml_dct.pop("type"))
    #     return klass.load(yml_dct)

    @classmethod
    def _data_format_html(cls, datatype: ty.Union[str, DataType]) -> str:
        datatype_str = (
            datatype_label(datatype) if not isinstance(datatype, str) else datatype
        )
        if datatype_str.endswith("?"):
            datatype_str = datatype_str[:-1] + " (optional)"

        return (
            f'<span data-toggle="tooltip" data-placement="bottom" title="{datatype_str}" '
            f'aria-label="{datatype_str}">{datatype_str}</span>'
        )

    DOCKERFILE_README_TEMPLATE = """
        The following Docker image was generated by Pydra2App v{} to enable the
        commands to be run in the XNAT container service. See
        https://raw.githubusercontent.com/Australian-Imaging-Service/pydra2app/main/LICENSE
        for licence.

        {}

        """


class MarkdownTable:
    def __init__(self, f: ty.IO[str], *headers: str) -> None:
        self.headers = tuple(headers)

        self.f = f
        self._write_header()

    def _write_header(self) -> None:
        self.write_row(*self.headers)
        self.write_row(*("-" * len(x) for x in self.headers))

    def write_row(self, *cols_tple: str) -> None:
        cols = list(cols_tple)
        if len(cols) > len(self.headers):
            raise ValueError(
                f"More entries in row ({len(cols)} than columns ({len(self.headers)})"
            )

        # pad empty column entries if there's not enough
        cols += [""] * (len(self.headers) - len(cols))

        # TODO handle new lines in col
        self.f.write(
            "|" + "|".join(str(col).replace("|", "\\|") for col in cols) + "|\n"
        )


def escaped_md(value: str) -> str:
    if not value:
        return ""
    return f"`{value}`"
