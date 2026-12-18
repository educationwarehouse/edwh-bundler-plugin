import datetime as dt
import io
import os
import re
import sqlite3
import sys
import typing
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from shutil import rmtree
from typing import Optional

import dotenv
import edwh
import invoke
import tomlkit
import yaml
from edwarp import extract_contents_for_css, extract_contents_for_js, prepend_global_css_variables, truthy
from edwh import improved_task as task
from ewok import Context
from expandvars import expandvars


def now():
    """
    Backwards and forwards compatible way to get the current datetime in UTC.
    """
    return datetime.now(dt.UTC)


def load_dotenv_once(_={}):
    """
    Parse .env once, since it's stored in `os.environ` after.

    For some reason, `find_dotenv(usecwd=True)` seems to be required for proper .env detection.
    """
    if _.get("seen"):
        return False

    dotenv_path = dotenv.find_dotenv(usecwd=True)
    dotenv.load_dotenv(dotenv_path)
    _["seen"] = True
    return True


# prgram is created in __init__

# defaults/consts
DEFAULT_INPUT = "bundle.yaml"
DEFAULT_INPUT_LTS = "bundle-lts.yaml"
DEFAULT_OUTPUT_JS = "bundle.js"
DEFAULT_OUTPUT_CSS = "bundle.css"

TMP = Path("/tmp")

TEMP_OUTPUT_DIR = TMP / "bundle-build"
TEMP_OUTPUT = ".bundle_tmp"
DEFAULT_ASSETS_DB = TMP / "lts_assets.db"
DEFAULT_ASSETS_SQL = "py4web/apps/lts/databases/lts_assets.sql"


def convert_data(data: dict[str, typing.Any] | list[typing.Any] | typing.Any):
    """
    Recursively replace "-" in keys to "_"
    """
    if isinstance(data, dict):
        return {key.replace("-", "_"): convert_data(value) for key, value in data.items()}
    elif isinstance(data, list):
        return [convert_data(value) for value in data]
    else:
        # normal value, don't change!
        return data


def _load_config_yaml(fname: str):
    with open(fname) as f:
        data = yaml.load(f, yaml.SafeLoader)

    return convert_data(data)


def _load_config_toml(fname: str, key: str = ""):
    with open(fname) as f:
        data = tomlkit.load(f)

    if key:
        for part in key.split("."):
            data = data.get(part)
            if data is None:
                # key not found in toml!
                return {}

    return convert_data(data)


def _load_config_pyproject():
    data = _load_config_toml("pyproject.toml", key="tool.edwh.bundler")
    data = data or _load_config_toml("pyproject.toml", key="tool.edwh.bundle")
    return "pyproject.toml", data


def _load_config(fname: str = DEFAULT_INPUT, strict=False) -> tuple[str, dict]:
    """
    Load yaml config from file name, default to empty or error if strict
    """
    if os.path.exists(fname) and fname.endswith((".yml", ".yaml")):
        # load default or user-defined yaml
        return fname, _load_config_yaml(fname)
    elif os.path.exists(fname) and fname.endswith(".toml"):
        # load user defined toml
        if fname == "pyproject.toml":
            return _load_config_pyproject()
        else:
            return fname, _load_config_toml(fname)
    elif fname == DEFAULT_INPUT and (altname := DEFAULT_INPUT.replace(".yaml", ".toml")) and os.path.exists(altname):
        # try bundle.toml
        return altname, _load_config_toml(altname)
    elif os.path.exists("pyproject.toml"):
        # look in pyproject
        return _load_config_pyproject()
    elif strict:
        # err !
        raise FileNotFoundError(fname)
    else:
        # fallback to empty config
        return "", {}


def load_config(fname: str = DEFAULT_INPUT, strict=True, verbose=False) -> dict[str, dict]:
    """
    Returns a dict of {name: config dict} where 'name' will be _ if bundle.yaml contains only one config.
    """
    file_used, data = _load_config(fname, strict=strict)

    if not data and strict:
        # empty config!
        raise ValueError(f"Config data found for `{file_used}` was empty!")
    elif verbose:
        print(f"Using config: {file_used}", file=sys.stderr)

    if data.get("configurations"):
        return data["configurations"]
    else:
        return {"_": data} if data else {}


@contextmanager
def start_buffer(temp: str | Path | typing.IO = TEMP_OUTPUT) -> typing.Iterator[typing.IO]:
    """
    Open a temp buffer file in append mode and first remove old version if that exists
    """
    if not isinstance(temp, (str, Path)):
        # already writable like io.StringIO or sys.stdout
        yield temp
        return

    path = Path(temp)

    if path.exists():
        path.unlink()

    # ensure the path to the file exists:
    path.parent.mkdir(parents=True, exist_ok=True)

    f = path.open("a")
    try:
        yield f
    finally:
        f.close()


def cli_or_config(
    value: typing.Any,
    config: dict,
    key: typing.Hashable,
    is_bool: bool = True,
    default: typing.Any = None,
) -> typing.Any:
    """
    Get a setting from either the config yaml or the cli (used to override config)
    cli > config > default

    Args:
        value: the value from cli, will override config if anything other than None
        config: the 'config' section of the config yaml
        key: config key to look in (under the 'config' section)
        is_bool: should the result always be a boolean? Useful cli arguments such as --cache y,
                     but should probably be False for named arguments such as --filename ...
        default: if the option can be found in neither the cli arguments or the config file, what should the value be?
    """
    return (truthy(value) if is_bool else value) if value is not None else config.get(key, default)


DOTENV_RE = re.compile(r"\${(.*?)}")

# Match ${UPPERCASE...} - starts with uppercase or underscore
ENV_VAR_RE = re.compile(r"\$\{[A-Z_][A-Z0-9_]*(?:[^}]*)?}|\$[A-Z_][A-Z0-9_]*\b")


def replace_placeholders(raw_string: str) -> str:
    """Replace only UPPERCASE ${VAR...} patterns using expandvars."""

    def replacer(match: re.Match[str]) -> str:
        placeholder = match.group(0)
        # Pass only this placeholder to expandvars
        return expandvars(placeholder)

    return ENV_VAR_RE.sub(replacer, raw_string)


def _fill_variables_from_dotenv(source: typing.Any) -> typing.Any:
    """
    Load ${VARIABLES} from .env and environmnt
    """
    load_dotenv_once()

    if isinstance(source, str):
        source = replace_placeholders(source)
    elif isinstance(source, list):
        source = [replace_placeholders(_) for _ in source]
    elif isinstance(source, dict):
        source = {k: _fill_variables_from_dotenv(v) for k, v in source.items()}
    elif source is None:
        return {}

    return source


def _fill_variables(setting: typing.Any, variables: dict[re.Pattern, str]) -> typing.Any:
    """
    If a string is passed as setting, the $variables in the string are filled.
    E.g. "$in_app/path/to/css" + {'in_app': 'apps/cmsx'} -> 'apps/cmsx/path/to/css'
    """
    if isinstance(setting, dict):
        # recursive fill nested values:
        return {k: _fill_variables(v, variables) for k, v in setting.items()}
    elif isinstance(setting, list):
        return [_fill_variables(s, variables) for s in setting]

    if "$" not in str(setting):
        return setting

    for reg, repl in variables.items():
        setting = reg.sub(str(repl), str(setting))

    return setting


@typing.overload
def fill_variables(setting: str, variables: dict[re.Pattern, str]) -> str:
    """
    If a string is passed as setting, the $variables in the string are filled.
    E.g. "$in_app/path/to/css" + {'in_app': 'apps/cmsx'} -> 'apps/cmsx/path/to/css'
    """


@typing.overload
def fill_variables(setting: dict, variables: dict[re.Pattern, str]) -> dict[str, str]:
    """
    If a dict of settings is passed, all values are filled. Keys are left alone.
    """


@typing.overload
def fill_variables(setting: str | Path | typing.IO, variables: dict[re.Pattern, str]) -> str | Path | typing.IO:
    """
    Output targets: strings are filled, Paths and IO objects (e.g. sys.stdout or io.StringIO) are passed through.
    """


def fill_variables(setting: typing.Any, variables: dict[re.Pattern, str]) -> typing.Any:
    """
    Fill in $variables in a dynamic setting. Also load $VARIABLES from .env
    E.g. "$in_app/path/to/${APPNAME}/css" + {'in_app': 'apps/cmsx'} + APPNAME=myapp -> 'apps/cmsx/path/to/myapp/css'
    """
    data = _fill_variables(setting, variables)
    return _fill_variables_from_dotenv(data)


def _regexify_settings(setting_dict: dict[str, typing.Any]) -> dict[re.Pattern, typing.Any]:
    """
    Convert a dict keys from string to a compiled regex pattern (/$string/)
    """
    return {re.compile(rf"\${key}"): value for key, value in setting_dict.items()}


def store_file_hash(input_filename: str | Path, output_filename: str | None = None):
    if output_filename is None:
        output_filename = f"{input_filename}.hash"
    c = invoke.Context()
    file_hash = calculate_file_hash(c, input_filename)
    with open(output_filename, "w") as f:
        f.write(file_hash)
    return output_filename


class FileHandler(typing.Protocol):
    # bijv. extract_contents_for_js, extract_contents_for_css
    __name__: str

    def __call__(
        self, file: typing.Any, settings: dict, cache: bool = ..., minify: bool = ..., verbose: bool = ...
    ) -> str: ...


def _handle_files(
    files: list | None,
    callback: FileHandler,
    output: str | Path | typing.IO,
    verbose: bool,
    use_cache: bool,
    minify: bool,
    store_hash: bool,
    settings: dict,
    postprocess: typing.Callable[[str, dict], str] | None = None,
):
    """
    Execute 'callback' (js or css specific) on all 'files'

    Args:
        files: list of files from the 'css' or 'js' section in the config yaml
        callback: method to execute to gather and process file contents
        output: final output file path to write to
        verbose: logs some info to stderr
        use_cache: use cache for online resources?
        minify: minify file contents?
        settings: other configuration options
    """
    re_settings = _regexify_settings(settings)

    output = fill_variables(output, re_settings)
    files = [fill_variables(f, re_settings) for f in files or []]
    settings = fill_variables(settings, re_settings)

    if verbose:
        print(
            f"Building {callback.__name__.split('_')[-1]} [verbose]\n{output=}\n",
            f"{minify=}\n",
            f"{use_cache=}\n",
            f"{store_hash=}\n",
            f"{files=}\n",
            file=sys.stderr,
        )

    if not files:
        if verbose:
            print("No files supplied, quitting", file=sys.stderr)
        return

    # if output starts with sqlite:// write to tmp and save to db later
    if isinstance(output, str) and output.startswith("sqlite://"):
        # database_path = output.split("sqlite://", 1)[1]
        output_filename = output.split("/")[-1]
        ts = datetime.now()
        ts = str(ts).replace(" ", "_")

        output_dir = TEMP_OUTPUT_DIR / ts
        output_dir.mkdir(parents=True, exist_ok=True)
        output = output_dir / output_filename

    final = ""

    for inf in files:
        if not inf:
            # empty - skip
            continue

        if not minify:
            src = str(inf).replace("/*", "//").replace("*/", "")
            final += f"/* SOURCE: {src} */\n"

        res = callback(inf, settings, cache=use_cache, minify=minify, verbose=verbose)

        final += res.strip() + "\n"
        if verbose:
            print(f"Handled {inf}", file=sys.stderr)

    if postprocess:
        final = postprocess(final, settings)

    with start_buffer(output) as outputf:
        outputf.write(final)

    if verbose:
        print(f"Written final bundle to {output}", file=sys.stderr)

    if store_hash and isinstance(output, (str, Path)):
        # can't hash an in-memory buffer or stdout
        hash_file = store_file_hash(output)

        print((output, hash_file))
        return output, hash_file

    print(output)
    return output


@task(iterable=["files"])
def build_js(
    _,
    files: list[str] | None = None,
    config: str = DEFAULT_INPUT,
    verbose: bool = False,
    # overrule config:
    output: str | typing.IO | None = None,  # DEFAULT_OUTPUT_JS
    minify: bool | None = None,
    use_cache: bool | None = None,
    save_hash: bool | None = None,
    version: str | None = None,
    stdout: bool = False,  # overrides output
    name: Optional[str] = None,
):
    """
    Build the JS bundle (cli only)
    """
    configs = load_config(config)

    results = {}
    for config_name, config_dict in configs.items():
        if name and config_name != name:
            continue
        if verbose:
            print(f"Starting on JS for `{config_name}`")

        files = files or config_dict.get("js")

        if not files:
            raise NotFound("js")

        settings = config_dict.get("config", {})

        settings["version"] = cli_or_config(version, settings, "version", is_bool=False, default="latest")

        results[config_name] = _handle_files(
            files,
            extract_contents_for_js,
            verbose=verbose,
            output=(
                sys.stdout
                if stdout
                else cli_or_config(output, settings, "output_js", is_bool=False) or DEFAULT_OUTPUT_JS
            ),
            use_cache=cli_or_config(use_cache, settings, "cache", default=True),
            store_hash=cli_or_config(save_hash, settings, "hash"),
            minify=cli_or_config(minify, settings, "minify"),
            settings=settings,
        )

    return results


# import version:
@typing.overload
def bundle_js(
    files: list[str] | None = None,
    verbose: bool = False,
    output: None = None,
    minify: bool = True,
    use_cache: bool = True,
    save_hash: bool = False,
    **settings: typing.Any,
) -> str: ...


@typing.overload
def bundle_js(
    files: list[str] | None = None,
    verbose: bool = False,
    *,
    output: str | typing.IO,
    minify: bool = True,
    use_cache: bool = True,
    save_hash: bool = False,
    **settings: typing.Any,
) -> str | typing.IO: ...


def bundle_js(
    files: list[str] | None = None,
    verbose: bool = False,
    output: str | typing.IO | None = None,
    minify: bool = True,
    use_cache: bool = True,
    save_hash: bool = False,
    **settings: typing.Any,
) -> str | typing.IO:
    """
    Importable version of 'build_js'.
    If output is left as None, the bundled code will be returned as a string

    Args:
        files: list of things to bundle
        verbose: print some info to stderr?
        output: filepath or IO to write to
        minify: minify files?
        use_cache: save external files to disk for re-use?
        save_hash: store an additional .hash file after bundling?

    Returns: bundle of JS
    """
    if output is None:
        output = io.StringIO()

    _handle_files(
        files,
        extract_contents_for_js,
        output,
        verbose=verbose,
        use_cache=use_cache,
        store_hash=save_hash,
        minify=minify,
        settings=settings,
    )

    if not isinstance(output, io.StringIO):
        return output

    output.seek(0)
    return output.read()


@dataclass
class NotFound(Exception):
    """
    Raised when specified files could not be found.
    """

    type: typing.Literal["js", "css"]

    def __str__(self):
        return f"Please specify either --files or the {self.type} key in a config yaml (e.g. bundle.yaml)"


@task(
    iterable=["files"],
)
def build_css(
    _,
    files: list[str] | None = None,
    config: str = DEFAULT_INPUT,
    verbose: bool = False,
    # overrule config:
    output: str | typing.IO | None = None,  # DEFAULT_OUTPUT_CSS
    minify: bool | None = None,
    use_cache: bool | None = None,
    save_hash: bool | None = None,
    version: str | None = None,
    stdout: bool = False,  # overrides output
    name: Optional[str] = None,
):
    """
    Build the CSS bundle (cli only)
    """
    configs = load_config(config)

    result = {}
    for config_name, config_dict in configs.items():
        if name and config_name != name:
            continue
        if verbose:
            print(f"Starting on JS for `{config_name}`")

        settings = config_dict.get("config", {})

        settings["version"] = cli_or_config(version, settings, "version", is_bool=False, default="latest")

        if not (files := (files or config_dict.get("css"))):
            raise NotFound("css")

        result[config_name] = _handle_files(
            files,
            extract_contents_for_css,
            verbose=verbose,
            output=(
                sys.stdout
                if stdout
                else cli_or_config(output, settings, "output_css", is_bool=False) or DEFAULT_OUTPUT_CSS
            ),
            use_cache=cli_or_config(use_cache, settings, "cache", default=True),
            store_hash=cli_or_config(save_hash, settings, "hash"),
            minify=cli_or_config(minify, settings, "minify"),
            settings=settings,
            postprocess=prepend_global_css_variables,
        )

    return result


# import version:
@typing.overload
def bundle_css(
    files: list[str] | None = None,
    verbose: bool = False,
    output: None = None,
    minify: bool = True,
    use_cache: bool = True,
    save_hash: bool = False,
    **settings: typing.Any,
) -> str: ...


@typing.overload
def bundle_css(
    files: list[str] | None = None,
    verbose: bool = False,
    *,
    output: str | typing.IO,
    minify: bool = True,
    use_cache: bool = True,
    save_hash: bool = False,
    **settings: typing.Any,
) -> str | typing.IO: ...


def bundle_css(
    files: list[str] | None = None,
    verbose: bool = False,
    output: str | typing.IO | None = None,
    minify: bool = True,
    use_cache: bool = True,
    save_hash: bool = False,
    **settings: typing.Any,
) -> str | typing.IO:
    """
    Importable version of 'build_css'.
    If output is left as None, the bundled code will be returned as a string

    Args:
        files: list of things to bundle
        verbose: print some info to stderr?
        output: filepath or IO to write to
        minify: minify files?
        use_cache: save external files to disk for re-use?
        save_hash: should an additional .hash file be stored after generating the bundle?

    Returns: bundle of CSS
    """
    if output is None:
        output = io.StringIO()

    _handle_files(
        files,
        extract_contents_for_css,
        output,
        verbose=verbose,
        use_cache=use_cache,
        store_hash=save_hash,
        minify=minify,
        settings=settings,
    )

    if not isinstance(output, io.StringIO):
        return output

    output.seek(0)
    return output.read()


@task(iterable=["files"], hookable=False)
def build(
    c,
    config: str = DEFAULT_INPUT,
    verbose: bool = False,
    # defaults from config, can be overwritten:
    output_js: str | None = None,  # DEFAULT_OUTPUT_JS
    output_css: str | None = None,  # DEFAULT_OUTPUT_CSS
    minify: bool | None = None,
    use_cache: bool | None = None,
    save_hash: bool | None = None,
    version: str | None = None,
    name: Optional[str] = None,
):
    """
    Build the JS and CSS bundle
    """

    configs = load_config(config, verbose=True)

    result = []

    for config_name, config_dict in configs.items():
        if name and config_name != name:
            continue

        settings = config_dict.get("config", {})

        do_minify = cli_or_config(minify, settings, "minify")
        do_use_cache = cli_or_config(use_cache, settings, "cache", default=True)
        do_save_hash = cli_or_config(save_hash, settings, "hash")

        # second argument of build_ is None, so files will be loaded from config.
        # --files can be supplied for the build-js or build-css methods, but not for normal build
        # since it would be too ambiguous to determine whether the files should be compiled as JS or CSS.
        try:
            result.append(
                build_js(
                    c,
                    None,
                    config,
                    verbose,
                    output_js,
                    do_minify,
                    do_use_cache,
                    do_save_hash,
                    version,
                    stdout=False,
                    name=config_name,
                )
            )
        except NotFound as e:
            warnings.warn(str(e), source=e)

        try:
            result.append(
                build_css(
                    c,
                    None,
                    config,
                    verbose,
                    output_css,
                    do_minify,
                    do_use_cache,
                    do_save_hash,
                    version,
                    stdout=False,
                    name=config_name,
                ),
            )
        except NotFound as e:
            warnings.warn(str(e), source=e)

    return result


def XOR(first, *extra):
    """
    Exclusive or: only returns True when exactly one of the arguments is Truthy.
    """
    result = bool(first)
    for item in extra:
        result ^= bool(item)

    return result


def dict_factory(cursor: sqlite3.Cursor, row: tuple[typing.Any, ...]) -> dict[str, typing.Any]:
    """
    Return a dict of {column name: value} for an sqlite row.
    """
    return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}


def assert_chmod_777(c: Context, filepath: str | list[str]):
    filepaths: list[str] = [filepath] if isinstance(filepath, str) else filepath

    # filepaths with incorrect chmod are collected,
    #  so require_sudo only has to be executed if any chmod has to happen
    #  skipping annoying sudo prompts when sudo is not actually used
    todos = []
    for fp in filepaths:
        resp = c.run(f'stat --format "%a  %n" {fp}', hide=True)
        assert resp is not None
        chmod = resp.stdout.split(" ")[0]
        if chmod != "777":
            todos.append(fp)

    if todos:
        edwh.tasks.require_sudo(c)  # can't chmod without sudo
    for todo in todos:
        c.sudo(f"chmod 777 {todo}")


def create_bundle_version_table():
    sql = """
    CREATE TABLE IF NOT EXISTS "bundle_version"(
        "id" INTEGER PRIMARY KEY AUTOINCREMENT,
        "filetype" CHAR(512),
        "version" CHAR(512),
        "filename" CHAR(512),
        "major" INTEGER,
        "minor" INTEGER,
        "patch" INTEGER,
        "hash" CHAR(512),
        "created_at" TIMESTAMP,
        "changelog" TEXT,
        "contents" TEXT
    );
    """
    return sql


def assert_file_exists(c: Context, db_file: str, sql_file: str):
    db_filepath = Path(db_file)
    sql_filepath = Path(sql_file)

    if not db_filepath.parent.exists():
        db_filepath.parent.mkdir(parents=True)
    if not sql_filepath.parent.exists():
        sql_filepath.parent.mkdir(parents=True)

    if not sql_filepath.exists() and not db_filepath.exists():
        # db nor sql exist -> start from scratch
        sql_filepath.touch()
        db_filepath.touch()
        with sqlite3.connect(db_file) as con:
            con.execute(create_bundle_version_table())
            con.commit()
    elif not sql_filepath.exists():
        # db exists, sql doesn't
        sql_filepath.touch()
    elif not db_filepath.exists():
        # load existing
        c.run(f"sqlite3 {db_filepath} < {sql_filepath}")


def config_setting(key, default=None, config=None, config_path=None, config_name="_"):
    if not config:
        config = load_config(config_path or DEFAULT_INPUT_LTS)
    re_settings = _regexify_settings(config)

    if config_name in config:
        config = config[config_name]

    var = config.get(key) or config.get("config", {}).get(key, default)
    return fill_variables(var, re_settings)


# def setup_db(c: Context, config_path=DEFAULT_INPUT_LTS) -> sqlite3.Connection:
#     """
#     note: this does NOT work with multiple configurations in one yaml yet!!
#     """
#     db_path = config_setting("output_db", DEFAULT_ASSETS_DB, config_path=config_path)
#     sql_path = config_setting("output_sql", DEFAULT_ASSETS_SQL, config_path=config_path)
#
#     assert_file_exists(c, db_path, sql_path)
#     assert_chmod_777(c, [db_path, sql_path])
#     con = sqlite3.connect(db_path)
#     con.row_factory = dict_factory
#     return con


@contextmanager
def ensure_temporary(somepath: Path):
    # make sure the path exists on start and is removed on end
    somepath.mkdir(parents=True, exist_ok=True)

    try:
        yield
    finally:
        rmtree(TEMP_OUTPUT_DIR)


@contextmanager
def db_connection(c: Context, config_path=DEFAULT_INPUT_LTS):
    """
    note: this does NOT work with multiple configurations in one yaml yet!!
    """
    # replacement of setup_db that works as a context manager,
    # so we can clean up the temporary database after the context is done

    db_path = config_setting("output_db", DEFAULT_ASSETS_DB, config_path=config_path)
    sql_path = config_setting("output_sql", DEFAULT_ASSETS_SQL, config_path=config_path)

    assert_file_exists(c, db_path, sql_path)
    assert_chmod_777(c, [db_path, sql_path])
    con = sqlite3.connect(db_path)
    con.row_factory = dict_factory

    try:
        yield con
    finally:
        DEFAULT_ASSETS_DB.unlink(missing_ok=True)


def get_latest_version(db: sqlite3.Connection, filetype: str | None = None) -> dict:
    query = ["SELECT *", "FROM bundle_version"]

    if filetype:
        query.append(f"WHERE filetype = '{filetype}'")

    query.append("ORDER BY major DESC, minor DESC, patch DESC")

    cur = db.execute(" ".join(query))
    return cur.fetchone() or {}


def _update_assets_sql(c: Context, config: str | None = None):
    """
    ... todo docs ...
    Should be done after each db.commit()
    """
    # for line in db.iterdump():
    db_path = config_setting("output_db", DEFAULT_ASSETS_DB, config_path=config)
    sql_path = config_setting("output_sql", DEFAULT_ASSETS_SQL, config_path=config)

    c.run(f"sqlite3 {db_path} .dump > {sql_path}", hide=True)


@task()
def update_assets_sql(c, config: str | None = None):
    _update_assets_sql(c, config)


def insert_version(c: Context, db: sqlite3.Connection, values: dict, config: str | None = None):
    columns = ", ".join(values.keys())
    placeholders = ":" + ", :".join(values.keys())

    query = "INSERT INTO bundle_version ({}) VALUES ({})"

    db.execute(query.format(columns, placeholders), values)
    db.commit()
    _update_assets_sql(c, config)


def version_exists(db: sqlite3.Connection, filetype: str, version: str):
    query = "SELECT COUNT(*) AS c FROM bundle_version WHERE filetype = ? AND version = ?;"

    return db.execute(query, (filetype, version)).fetchone()["c"] > 0


def prompt_changelog(db: sqlite3.Connection, filename: str, filetype: str, version: str):
    load_dotenv_once()

    query = "SELECT id, changelog FROM bundle_version WHERE filename = ? AND filetype = ? AND version = ?;"
    row = db.execute(query, (filename, filetype, version)).fetchone()
    if row["changelog"]:
        print("Changelog already filled in! ", "It can be updated at:")
    else:
        print(f"Please fill in a changelog for this {filetype} publication at: ")

    idx = row["id"]

    hostingdomain = os.environ.get("HOSTINGDOMAIN", "your.domain")

    print(f"https://py4web.{hostingdomain}/lts/manage_versions/edit/{idx}")


@task()
def show_changelog_url(c, filename, filetype, version, config=DEFAULT_INPUT_LTS):
    """
    note: this does NOT work with multiple configurations in one yaml yet!!
    """
    with db_connection(c, config) as db:
        prompt_changelog(db, filename, filetype, version)


def confirm(prompt: str, force=False) -> bool:
    return force or truthy(input(prompt))


def _decide_new_version(major: int, minor: int, patch: int, previous: dict, version: str | None):
    if not any((version, major, minor, patch)):
        print("Previous version is:", previous.get("version", "0.0.0"))
        version = input("Which version would you like to publish? ")
    elif not XOR(version, major, minor, patch):
        # error on more than one:
        raise ValueError("Please specify only one of --version, --major, --minor or --patch")
    elif major:
        new_major = previous.get("major", 0) + 1
        version = f"{new_major}.0.0"
    elif minor:
        major = previous.get("major", 0)
        new_minor = previous.get("minor", 0) + 1
        version = f"{major}.{new_minor}.0"
    elif patch:
        major = previous.get("major", 0)
        minor = previous.get("minor", 0)
        new_patch = previous.get("patch", 0) + 1
        version = f"{major}.{minor}.{new_patch}"
    assert version is not None  # set by one of the branches above
    version_re = re.compile(r"^(\d{1,3})(\.\d{1,3})?(\.\d{1,3})?$")
    if not (groups := version_re.findall(version)):
        raise ValueError(f"Invalid version {version}. Please use the format major.major.patch (e.g. 3.5.0)")
    major, minor, patch = (
        int(groups[0][0]),
        int(groups[0][1].strip(".") or 0),
        int(groups[0][2].strip(".") or 0),
    )
    version = f"{major}.{minor}.{patch}"
    return major, minor, patch, version


def calculate_file_hash(c: invoke.Context, filename: str | Path) -> str:
    result = c.run(f"sha1sum {filename}", hide=True)
    assert result is not None
    return result.stdout.split(" ")[0]


@task()
def publish(
    c: Context,
    version: str | None = None,
    config: str = DEFAULT_INPUT_LTS,  # note: goes BEFORE 'css' so this one claims -c !
    major: bool = False,
    minor: bool = False,
    patch: bool = False,
    js: bool = True,
    css: bool = True,
    verbose: bool = False,
    force: bool = False,
):
    """
    note: this does NOT work with multiple configurations in one yaml yet!!
    """
    load_dotenv_once()
    with db_connection(c, config) as db, ensure_temporary(TEMP_OUTPUT_DIR):
        previous = get_latest_version(db, "js")

        major, minor, patch, version = _decide_new_version(major, minor, patch, previous, version)

        if js and version_exists(db, "js", version):
            print(f"JS Version {version} already exists!")
            js = confirm("Are you sure you want to overwrite it? ", force)

        if css and version_exists(db, "css", version):
            print(f"CSS Version {version} already exists!")
            css = confirm("Are you sure you want to overwrite it? ", force)

        output_js = {}
        if js:
            output_js = build_js(c, config=config, version=version, verbose=verbose)

        output_css = {}
        if css:
            output_css = build_css(c, config=config, version=version, verbose=verbose)

        for key, js_file in output_js.items():
            if isinstance(js_file, tuple):
                # (file, hash)
                js_file = js_file[0]

            go, file_hash, filename, file_contents = _should_publish(c, force, js_file, previous.get("hash"), "JS")

            if go:
                insert_version(
                    c,
                    db,
                    {
                        "filetype": "js",
                        "version": version,
                        "filename": filename,
                        "major": major,
                        "minor": minor,
                        "patch": patch,
                        "hash": file_hash,
                        "created_at": now(),
                        "changelog": "",
                        "contents": file_contents,
                    },
                    config=config,
                )
                print(f"{filename} (JS) version {version} published.")
                prompt_changelog(db, filename, "js", version)

        for key, css_file in output_css.items():
            if isinstance(css_file, tuple):
                # (file, hash)
                css_file = css_file[0]

            previous_css = get_latest_version(db, "css")
            go, file_hash, filename, file_contents = _should_publish(
                c, force, css_file, previous_css.get("hash"), "CSS"
            )

            if go:
                insert_version(
                    c,
                    db,
                    {
                        "filetype": "css",
                        "version": version,
                        "filename": filename,
                        "major": major,
                        "minor": minor,
                        "patch": patch,
                        "hash": file_hash,
                        "created_at": now(),
                        "changelog": "",
                        "contents": file_contents,
                    },
                    config=config,
                )
                print(f"{filename} (CSS) version {version} published.")
                prompt_changelog(db, filename, "css", version)


def _should_publish(
    c: Context,
    force: bool,
    output_filename: str | Path,
    previous_hash: str | None,
    filetype: typing.Literal["JS", "CSS"],
):
    output_path = Path(output_filename)

    file_hash = calculate_file_hash(c, output_path)
    if file_hash == previous_hash:
        print(f"{filetype} hash matches previous version.")
        go = confirm("Are you sure you want to release a new version? [yN] ", force)
    else:
        go = True
    if not go:
        return False, None, None, None

    # if go:
    file_contents = output_path.read_text(encoding="UTF-8")

    return True, file_hash, output_path.name, file_contents


@task(name="list")
def list_versions(c, config=DEFAULT_INPUT_LTS):
    """
    note: this does NOT work with multiple configurations in one yaml yet!!
    """
    with db_connection(c, config) as db:
        for row in db.execute(
            "SELECT filetype, version FROM bundle_version ORDER BY major DESC, minor DESC, patch DESC"
        ).fetchall():
            print(row)


@task()
def reset(c, config=DEFAULT_INPUT_LTS):
    """
    note: this does NOT work with multiple configurations in one yaml yet!!
    """

    if not confirm("Are you sure you want to reset the versions database? [yN]"):
        print("Wise.")
        return

    with db_connection(c, config) as db:
        # noinspection SqlWithoutWhere
        # ^ that's the whole point of 'reset'.
        db.execute("DELETE FROM bundle_version;")
        db.commit()
        _update_assets_sql(c, config)

        assert db.execute("SELECT COUNT(*) AS c FROM bundle_version;").fetchone()["c"] == 0


@task()
def settings(
    _,
    config: str = DEFAULT_INPUT,
    verbose: bool = False,
    name: Optional[str] = None,
):
    configs = load_config(config)

    result = {}
    for config_name, config_dict in configs.items():
        if name and config_name != name:
            continue
        if verbose:
            print(f"Starting on JS for `{config_name}`")

        settings = config_dict.get("config", {})
        re_settings = _regexify_settings(settings)
        settings = fill_variables(settings, re_settings)

        result[config_name] = settings

    print(yaml.dump(result))
