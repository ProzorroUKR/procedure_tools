import argparse
import copy
import logging
import os
import random
import sys
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import requests

from procedure_tools.client import API_PATH_PREFIX_DEFAULT
from procedure_tools.fake import fake, fake_en
from procedure_tools.runner import process_tools
from procedure_tools.steps import get_numberless_filename
from procedure_tools.utils import adapters
from procedure_tools.utils.data import (
    ACCELERATION_DEFAULT,
    SUBMISSION_QUICK_NO_AUCTION,
    SUBMISSIONS,
    WAIT_EDR_QUAL,
    WAIT_EVENTS,
)
from procedure_tools.utils.env import (
    ENV_SELECT_VAR,
    EXTEND_ARGS,
    REQUIRED_ARGS,
    EnvFileNotFound,
    EnvValue,
    EnvValueError,
    first_set,
    load_run_env,
)
from procedure_tools.utils.file import (
    DATA_DIR_DEFAULT,
    get_data_path,
    get_default_data_dirs,
)
from procedure_tools.utils.handlers import EX_DATAERR, EX_OK
from procedure_tools.utils.runtime import (
    STATUS_DISABLED,
    ResultRow,
    RunController,
    log_results_summary,
    set_controller,
    status_from_code,
)
from procedure_tools.utils.style import (
    fore_info,
    fore_log_level,
    get_log_prefix,
    set_log_prefix,
)
from procedure_tools.version import __version__

logger = logging.getLogger(__name__)


LOG_DATEFMT = "%H:%M:%S"

LOG_FORMAT_DEFAULT = "%(asctime)s %(prefix)s%(message)s"
LOG_FORMAT_DEBUG = "%(asctime)s %(levelname)s %(name)s %(prefix)s%(message)s"


class OutputFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dfmt = datefmt if datefmt is not None else self.datefmt
        plain = super().formatTime(record, dfmt)
        return fore_log_level(f"[{plain}]", getattr(record, "level", record.levelname))

    def format(self, record: logging.LogRecord) -> str:
        if not hasattr(record, "prefix"):
            record.prefix = ""
        return super().format(record)


class OutputFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        level = record.levelname
        record.level = level  # back up uncolored levelname
        record.levelname = fore_log_level(level, level)
        record.name = fore_log_level(record.name or "", level)
        prefix = get_log_prefix()
        record.prefix = f"{fore_info('[' + prefix + ']')} " if prefix else ""
        return True


OUTPUT_FILTER = OutputFilter()
OUTPUT_FORMATTER = OutputFormatter(LOG_FORMAT_DEFAULT, datefmt=LOG_DATEFMT)

logging.basicConfig(stream=sys.stdout, level=logging.DEBUG)
for root_handler in logging.root.handlers:
    root_handler.addFilter(OUTPUT_FILTER)
    root_handler.setFormatter(OUTPUT_FORMATTER)


def apply_debug_log_format(debug: bool) -> None:
    fmt = LOG_FORMAT_DEBUG if debug else LOG_FORMAT_DEFAULT
    formatter = OutputFormatter(fmt, datefmt=LOG_DATEFMT)
    for handler in logging.root.handlers:
        handler.setFormatter(formatter)


class ArgumentParserFormatter(argparse.RawTextHelpFormatter):
    def _format_action(self, action: argparse.Action) -> str:
        return "\n\n" + super()._format_action(action)


def format_choices(choices: Iterable[str]) -> str:
    return " - " + "\n - ".join(choices)


def set_faker_seed(args: argparse.Namespace) -> None:
    faker_seed = args.seed or random.randint(0, 1000000)
    logger.info(f"Using seed {faker_seed}\n")
    fake.seed_instance(faker_seed)
    fake_en.seed_instance(faker_seed)


def exit_code(value: object) -> int:
    if value is None:
        return EX_OK
    if isinstance(value, int):
        return value
    return 1


def run_result_error(exc: BaseException) -> str:
    message = getattr(exc, "message", None)
    if message:
        return str(message).strip()
    text = str(exc).strip()
    name = type(exc).__name__
    if name in ("ProcedureExit", "SystemExit"):
        return text or name
    if not text:
        return name
    return f"{name}: {text}"


def run_data_dir(
    args: argparse.Namespace,
    session: requests.Session | None = None,
    controller: RunController | None = None,
) -> tuple[int, str | None]:
    result: tuple[int, str | None]
    close_session = False
    if session is None:
        session = requests.Session()
        adapters.mount(session)
        close_session = True
    data_dir = args.data
    if controller:
        controller.mark_started(data_dir)
    try:
        data_path = get_data_path(args.data)
        if data_path is None:
            logger.error("Data path not found.\n")
            result = EX_DATAERR, "Data path not found"
        else:
            process_tools(args, session=session)
            logger.info("Completed.\n")
            result = EX_OK, None
    except SystemExit as e:
        code = exit_code(e.code)
        if code == EX_OK:
            logger.info("Completed.\n")
            result = code, None
        else:
            result = code, run_result_error(e)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.exception("Failed")
        result = 1, run_result_error(e)
    finally:
        if close_session:
            session.close()
    if controller:
        controller.mark_finished(data_dir, *result)
    return result


def run_data_dir_parallel(
    args: argparse.Namespace, data_dir: str, controller: RunController | None = None
) -> tuple[int, str | None]:
    folder_args = copy.copy(args)
    folder_args.data = data_dir
    set_log_prefix(data_dir)
    try:
        set_faker_seed(folder_args)
        return run_data_dir(folder_args, controller=controller)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.exception("Failed")
        result = 1, run_result_error(e)
        if controller:
            controller.mark_finished(data_dir, *result)
        return result
    finally:
        set_log_prefix(None)


def get_disabled_data_dirs(data_dirs: Sequence[str], disabled: Iterable[str] | None) -> list[str]:
    """The data folders of the run that are listed as disabled, in run order."""
    disabled_keys = {os.path.normpath(data_dir) for data_dir in disabled or ()}
    return [data_dir for data_dir in data_dirs if os.path.normpath(data_dir) in disabled_keys]


def run(args: argparse.Namespace, session: requests.Session | None = None) -> None:
    if args.stop:
        args.stop = get_numberless_filename(args.stop)

    if args.pause:
        args.pause = [get_numberless_filename(filename) for filename in args.pause]
    args.wait = args.wait or []

    data_dirs = args.data if isinstance(args.data, list) else [args.data]
    disabled = get_disabled_data_dirs(data_dirs, getattr(args, "disable_data", None))
    enabled = [data_dir for data_dir in data_dirs if data_dir not in disabled]
    controller = RunController(data_dirs, disabled=disabled)
    set_controller(controller)
    controller.start()
    interrupted = False
    codes: dict[str, tuple[int | None, str | None]] = {}

    def result_row(data_dir: str) -> ResultRow:
        if data_dir in disabled:
            return data_dir, STATUS_DISABLED, None, None
        code, error = codes.get(data_dir) or (None, None)
        return data_dir, status_from_code(code), error, controller.elapsed(data_dir)

    try:
        if disabled:
            logger.info("Disabled: " + ", ".join(disabled) + "\n")
        if args.parallel is not None and len(enabled) > 1:
            max_workers = args.parallel or len(enabled)
            max_workers = max(1, min(max_workers, len(enabled)))
            executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="procedure")
            try:
                futures = {
                    executor.submit(run_data_dir_parallel, args, data_dir, controller): data_dir for data_dir in enabled
                }
                for future in as_completed(futures):
                    data_dir = futures[future]
                    try:
                        codes[data_dir] = future.result()
                    except KeyboardInterrupt:
                        raise
                    except BaseException as e:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                        result = (1, run_result_error(e))
                        codes[data_dir] = result
                        controller.mark_finished(data_dir, *result)
            except KeyboardInterrupt:
                executor.shutdown(wait=False, cancel_futures=True)
                interrupted = True
                for future, data_dir in futures.items():
                    if data_dir in codes:
                        continue
                    if future.done() and not future.cancelled():
                        try:
                            codes[data_dir] = future.result()
                        except BaseException as e:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                            result = (1, run_result_error(e))
                            codes[data_dir] = result
                            controller.mark_finished(data_dir, *result)
                    else:
                        codes[data_dir] = (None, None)
                        controller.mark_finished(data_dir, None, None)
            else:
                executor.shutdown(wait=True)
        else:
            set_faker_seed(args)
            for index, data_dir in enumerate(enabled):
                args.data = data_dir
                set_log_prefix(data_dir if len(data_dirs) > 1 else None)
                if len(data_dirs) > 1:
                    logger.info(f"Starting {data_dir}\n")
                try:
                    controller.check_pause()
                    codes[data_dir] = run_data_dir(args, session=session, controller=controller)
                except KeyboardInterrupt:
                    for remaining in enabled[index:]:
                        controller.mark_finished(remaining, None, None)
                        codes[remaining] = (None, None)
                    interrupted = True
                    break
            set_log_prefix(None)

        results = [result_row(data_dir) for data_dir in data_dirs]
        if interrupted:
            print("\n")
        log_results_summary(results)
        if interrupted:
            raise KeyboardInterrupt
        failed = [codes[data_dir][0] for data_dir in enabled if codes.get(data_dir, (EX_OK, None))[0] != EX_OK]
        if failed:
            raise SystemExit(failed[0])
    finally:
        controller.stop()
        set_controller(None)


def _env_help() -> str:
    return (
        "env file or environment name for this run "
        f"(default: {ENV_SELECT_VAR} or .env if present; CLI arguments override the file).\n"
        "Looks up .env.<name>, <name>.env, or envs/<name>"
    )


def build_parser(
    env_values: Mapping[str, EnvValue] | None = None,
    data_dirs: Iterable[str] | None = None,
    data_dir_default: str = DATA_DIR_DEFAULT,
) -> argparse.ArgumentParser:
    env_values = env_values or {}
    data_dirs = data_dirs if data_dirs is not None else get_default_data_dirs()
    parser = argparse.ArgumentParser(
        formatter_class=ArgumentParserFormatter,
    )
    parser.add_argument(
        "host",
        nargs="?",
        help="CDB API Host",
    )
    parser.add_argument(
        "token",
        nargs="?",
        help="CDB API Token",
    )
    parser.add_argument(
        "ds_host",
        nargs="?",
        help="DS API Host",
    )
    parser.add_argument(
        "ds_username",
        nargs="?",
        help="DS API Username",
    )
    parser.add_argument(
        "ds_password",
        nargs="?",
        help="DS API Password",
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=__version__,
    )
    parser.add_argument(
        "-E",
        "--env",
        help=_env_help(),
        metavar="sandbox",
    )
    parser.add_argument(
        "--host",
        dest="host_option",
        metavar="HOST",
        help="CDB API Host (env API_HOST)",
    )
    parser.add_argument(
        "--token",
        dest="token_option",
        metavar="TOKEN",
        help="CDB API Token (env API_TOKEN)",
    )
    parser.add_argument(
        "--ds-host",
        dest="ds_host_option",
        metavar="DS_HOST",
        help="DS API Host (env DS_HOST)",
    )
    parser.add_argument(
        "--ds-username",
        dest="ds_username_option",
        metavar="DS_USERNAME",
        help="DS API Username (env DS_USERNAME)",
    )
    parser.add_argument(
        "--ds-password",
        dest="ds_password_option",
        metavar="DS_PASSWORD",
        help="DS API Password (env DS_PASSWORD)",
    )
    parser.add_argument(
        "-a",
        "--acceleration",
        help="acceleration multiplier",
        metavar=str(ACCELERATION_DEFAULT),
        type=int,
        default=env_values.get("acceleration"),
    )
    parser.add_argument(
        "--time-offset",
        dest="time_offset",
        help="Move the sandbox tender clock (time_offset) instead of waiting for the tender dates (env TIME_OFFSET)",
        action=argparse.BooleanOptionalAction,
        default=bool(env_values.get("time_offset")),
    )
    parser.add_argument(
        "--time-offset-initial",
        dest="time_offset_initial",
        help="Create the tender (framework) in the sandbox clock with this offset in seconds, "
        "a negative one starts it in the past (env TIME_OFFSET_INITIAL)",
        metavar="-2592000",
        type=int,
        default=env_values.get("time_offset_initial"),
    )
    parser.add_argument(
        "--signature-verification-disabled",
        dest="signature_verification_disabled",
        help="Add signature-verification-disabled to procurementMethodDetails (env SIGNATURE_VERIFICATION_DISABLED)",
        action="store_true",
        default=bool(env_values.get("signature_verification_disabled")),
    )
    parser.add_argument(
        "-p",
        "--path",
        help="api path",
        metavar=str(API_PATH_PREFIX_DEFAULT),
        default=env_values.get("path", API_PATH_PREFIX_DEFAULT),
    )
    parser.add_argument(
        "-d",
        "--data",
        help=f"one or more data folders, custom path or one of (omit to run all; sequential unless --parallel):\n{format_choices(sorted(data_dirs))}",
        metavar=str(data_dir_default),
        action="extend",
        nargs="+",
    )
    parser.add_argument(
        "--disable-data",
        dest="disable_data",
        help="one or more data folders to skip (env DISABLE_DATA); they stay in the summary as disabled",
        metavar=str(data_dir_default),
        action="extend",
        nargs="+",
    )
    parser.add_argument(
        "--parallel",
        help="run data folders in parallel (optional max concurrent folders; omit N to run all)",
        metavar="N",
        nargs="?",
        const=0,
        default=env_values.get("parallel"),
        type=int,
    )
    parser.add_argument(
        "-m",
        "--submission",
        help=f"value for submissionMethodDetails, one of:\n{format_choices(SUBMISSIONS)}",
        metavar=str(SUBMISSION_QUICK_NO_AUCTION),
        default=env_values.get("submission"),
    )
    parser.add_argument(
        "-s",
        "--stop",
        help="data file name to stop after",
        metavar="tender_create.json",
        default=env_values.get("stop"),
    )
    parser.add_argument(
        "--pause",
        help="one or more data file names to pause after",
        metavar="tender_create.json",
        action="extend",
        nargs="+",
    )
    parser.add_argument(
        "-w",
        "--wait",
        help=f"one or more events to wait for:\n{format_choices(WAIT_EVENTS)}",
        metavar=WAIT_EDR_QUAL,
        action="extend",
        nargs="+",
    )
    parser.add_argument(
        "-e",
        "--seed",
        type=int,
        help="faker seed",
        default=env_values.get("seed"),
    )
    parser.add_argument(
        "--reviewer-token",
        help="reviewer token",
        default=env_values.get("reviewer_token"),
    )
    parser.add_argument(
        "--bot-token",
        help="bot token",
        default=env_values.get("bot_token"),
    )
    parser.add_argument(
        "--disable-complaints",
        dest="disable_complaints",
        help="Skip the complaint steps (the bot and reviewer flow)",
        action="store_true",
        default=bool(env_values.get("disable_complaints")),
    )
    parser.add_argument(
        "--disable-claims",
        dest="disable_claims",
        help="Skip the claim steps (answered by the tender owner)",
        action="store_true",
        default=bool(env_values.get("disable_claims")),
    )
    parser.add_argument(
        "--disable-questions",
        dest="disable_questions",
        help="Skip the tender question steps",
        action="store_true",
        default=bool(env_values.get("disable_questions")),
    )
    parser.add_argument(
        "--debug",
        help="Debug log level; also logs the timing of every request (connect, send, wait, download)",
        action="store_true",
        default=bool(env_values.get("debug")),
    )
    parser.add_argument(
        "--debug-req",
        "--debug-request",
        dest="debug_request",
        help="Log HTTP request/response bodies",
        action="store_true",
        default=bool(env_values.get("debug_request")),
    )
    parser.add_argument(
        "--debug-json-level",
        dest="debug_json_level",
        type=int,
        help="Fold debug request/response JSON to specified nesting level (>=0)",
        default=env_values.get("debug_json_level"),
    )
    return parser


def _parse_env_spec(argv: Sequence[str]) -> str | None:
    env_parser = argparse.ArgumentParser(add_help=False)
    env_parser.add_argument("-E", "--env")
    env_ns, _ = env_parser.parse_known_args(argv)
    env: str | None = env_ns.env
    return env


def apply_env_values(args: argparse.Namespace, env_values: Mapping[str, EnvValue]) -> None:
    args.host = first_set(args.host_option, args.host, env_values.get("host"))
    args.token = first_set(args.token_option, args.token, env_values.get("token"))
    args.ds_host = first_set(args.ds_host_option, args.ds_host, env_values.get("ds_host"))
    args.ds_username = first_set(args.ds_username_option, args.ds_username, env_values.get("ds_username"))
    args.ds_password = first_set(args.ds_password_option, args.ds_password, env_values.get("ds_password"))
    for dest in EXTEND_ARGS:
        if getattr(args, dest) is None and dest in env_values:
            setattr(args, dest, env_values[dest])


def parse_args(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    search_dirs: Sequence[str] | None = None,
    data_dirs: Iterable[str] | None = None,
    data_dir_default: str = DATA_DIR_DEFAULT,
) -> argparse.Namespace:
    argv = sys.argv[1:] if argv is None else argv
    parser_kwargs: dict[str, Any] = {"data_dirs": data_dirs, "data_dir_default": data_dir_default}
    if any(arg in ("-h", "--help", "-v", "--version") for arg in argv):
        parser = build_parser(**parser_kwargs)
        parser.parse_args(argv)

    env_spec = _parse_env_spec(argv)
    try:
        env_file, env_values = load_run_env(env_spec, environ=environ, search_dirs=search_dirs)
    except EnvFileNotFound as e:
        parser = build_parser(**parser_kwargs)
        parser.error(str(e))
    except EnvValueError as e:
        parser = build_parser(**parser_kwargs)
        parser.error(str(e))

    parser = build_parser(env_values, **parser_kwargs)
    args = parser.parse_args(argv)
    apply_env_values(args, env_values)
    args.env_file = env_file

    missing = [label for dest, label in REQUIRED_ARGS if not getattr(args, dest)]
    if missing:
        parser.error("the following arguments are required: " + ", ".join(missing))
    if args.debug_json_level is not None and args.debug_json_level < 0:
        parser.error("--debug-json-level must be >= 0")
    if args.parallel is not None and args.parallel < 0:
        parser.error("--parallel must be >= 0")
    return args


def main() -> None:
    """``procedure-tools`` command: the data files of a folder define the flow, see ``tools.runner``."""
    try:
        args = parse_args()
        apply_debug_log_format(args.debug)
        if args.env_file:
            logger.info(f"Using env file {args.env_file}\n")
        if not args.data:
            args.data = sorted(get_default_data_dirs())
        session = None
        if args.parallel is None:
            session = requests.Session()
            adapters.mount(session)
        run(args, session=session)
    except KeyboardInterrupt:
        os._exit(130)
    else:
        sys.exit(EX_OK)


if __name__ == "__main__":
    main()
