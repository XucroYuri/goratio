"""goratio 命令行入口。"""

import argparse
from datetime import date, datetime, timezone
import json
import math
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Optional, Sequence, TextIO

from . import __version__
from .agent import render_skill, serve as mcp_serve
from .attribution import DASHBOARD_POINT_LIMIT, build_attribution
from .backtest import run_episode_cost_backtest
from .cache import (
    CacheError,
    DataLoader,
    DataUnavailableError,
    LoadedData,
    import_standard_csv,
    raw_data_hash,
)
from .contracts import (
    build_contract_series,
    contract_csv_to_raw_market_data,
    read_contract_csv,
    run_contract_episode_net_backtest,
    summarize_roll_costs,
)
from .dataset import DataQualityError, PreparedMarketData, prepare_market_data
from .doctor import run_doctor
from .episode_study import run_episode_evidence_bundle
from .formal_v2 import (
    freeze_checklist,
    generate_v2_formal_report,
    generate_v2_overview,
)
from .evidence_gates import run_v2_evidence_bundle
from .episodes import (
    build_forward_episodes,
    chronological_split_date,
    split_episode_counts,
    summarize_episode_research,
)
from .labels import status_label
from .margin import summarize_batch_portfolio
from .plugins import KINDS, list_plugins
from .protocol_v2 import (
    PROTOCOL_V2_SPEC,
    factor_snapshot,
    factor_snapshot_variant_b,
)
from .providers import ProviderError, RawMarketData
from .reporting import build_result
from .research import UNAVAILABLE_STATUS, compare_source_results, run_research
from .stress import tail_stress_report
from .tradability import build_tradability_report
from .web import render_dashboard_html, serve_dashboard


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError("请输入有限数值")
    return number


def _positive_float(value: str) -> float:
    number = _finite_float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("请输入大于零的数值")
    return number


def _port_number(value: str) -> int:
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口须在 0–65535 之间")
    return port


def _command(commands, name, description, *, example=None):
    return commands.add_parser(
        name, help=description, description=description,
        epilog=f"示例\n  {example}" if example else None,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )


def _add_json(parser):
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出严格 JSON")


def _add_source_options(parser, *, period=None):
    parser.add_argument(
        "--source", choices=("cn_public", "yahoo_futures"), default="cn_public",
        help="价格来源（默认 %(default)s，新浪财经）",
    )
    parser.add_argument(
        "--timeout", type=_positive_float, default=10.0, metavar="SECONDS",
        help="每次网络请求的超时时间（默认 %(default)s 秒）",
    )
    if period is not None:
        parser.add_argument(
            "--period", choices=("3y", "5y", "10y"), default=period,
            help="研究窗口（默认 %(default)s）",
        )
        parser.add_argument(
            "--cache-only", action="store_true",
            help="仅读取本地价格缓存",
        )


def _add_horizon(parser):
    parser.add_argument(
        "--horizon", type=int, choices=(63, 126, 252), default=126,
        help="远期收益的共同交易日数（默认 %(default)s）",
    )


def _add_costs(parser, *, roll=True):
    parser.add_argument(
        "--cost-bps", type=_finite_float, default=20.0,
        help="往返成本（基点）（默认 %(default)s）",
    )
    if roll:
        parser.add_argument(
            "--roll-cost-bps", type=_finite_float, default=0.0,
            help="每笔换月成本（基点）（默认 %(default)s）",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="goratio", description="金油比价历史统计研究 / Gold–oil ratio research",
        epilog=("快速开始\n"
                "  goratio now\n"
                "  goratio update --import-csv prices.csv\n"
                "  goratio web serve --cache-only"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"goratio {__version__}",
                        help="显示版本")
    commands = parser.add_subparsers(dest="command", required=True, title="命令", metavar="COMMAND")
    for name, description, period in (
        ("now", "当前比值和样本覆盖", "5y"),
        ("analyze", "检验冻结的研究协议", "5y"),
        ("episode", "低分位事件压缩", "5y"),
        ("tradability", "合约规格与执行缺口", "5y"),
        ("episode-study", "样本外事件研究", "5y"),
        ("stress", "非正价格压力事件", "5y"),
        ("backtest", "成本后回测", "5y"),
        ("overview", "v2 研究总览", "10y"),
        ("formal", "v2 正式验收前报告", "10y"),
        ("evidence", "v2 组合证据门槛", "10y"),
    ):
        command = _command(commands, name, description)
        _add_source_options(command, period=period)
        _add_json(command)
        if name in ("episode", "backtest"):
            _add_horizon(command)
        if name in ("backtest", "formal", "evidence"):
            _add_costs(command)
        if name == "backtest":
            command.add_argument(
                "--t1-close", action="store_true",
                help="使用下一共同交易日收盘价",
            )
        if name == "tradability":
            command.add_argument(
                "--usdcny", type=_positive_float,
                help="人民币披露用 USD/CNY 汇率",
            )

    update = _command(commands, "update", "刷新缓存或导入自有 CSV",
                      example="goratio update --import-csv prices.csv")
    _add_source_options(update)
    update.add_argument("--import-csv", metavar="PATH", help="导入 UTF-8 CSV，列名 date,gold_close,oil_close")
    _add_json(update)

    contracts = _command(commands, "contracts", "合约级 CSV 工具")
    subcommands = contracts.add_subparsers(dest="contracts_command", required=True)
    for name, description in (
        ("inspect", "检查主力链和换月"),
        ("backtest", "成本回测"),
        ("portfolio", "批量持仓汇总"),
        ("net-backtest", "T+1 净收益回测"),
        ("roll-cost", "换月价差统计"),
    ):
        command = _command(subcommands, name, description)
        command.add_argument("--csv", required=True, metavar="PATH", help="合约 CSV 路径")
        _add_json(command)
        if name in ("backtest", "net-backtest", "portfolio"):
            _add_horizon(command)
        if name in ("backtest", "net-backtest"):
            _add_costs(command, roll=(name == "backtest"))
        if name == "backtest":
            command.add_argument("--roll-adjusted", action="store_true", help="使用换月调整序列")
        if name == "net-backtest":
            command.add_argument("--execution", choices=("open", "settle"), default="open",
                                 help="执行价格（默认 %(default)s）")
        if name == "portfolio":
            command.add_argument("--direction", type=int, choices=(-1, 1), default=1,
                                 help="方向（1 多，-1 空）（默认 %(default)s）")
            command.add_argument("--lots", type=int, default=1, help="手数（默认 %(default)s）")
            command.add_argument("--initial-capital", type=_positive_float, default=100000.0,
                                 help="初始资金（默认 %(default)s）")

    doctor = _command(commands, "doctor", "本地健康检查")
    _add_json(doctor)
    governance = _command(commands, "governance", "冻结验收清单")
    _add_json(governance)

    plugin = _command(commands, "plugin", "静态插件清单")
    plugin_commands = plugin.add_subparsers(dest="plugin_command", required=True)
    plugin_list = _command(plugin_commands, "list", "列出白名单插件")
    plugin_list.add_argument("--kind", choices=KINDS, help="按类型筛选")
    _add_json(plugin_list)

    mcp = _command(commands, "mcp", "只读 MCP 接口")
    mcp_commands = mcp.add_subparsers(dest="mcp_command", required=True)
    _command(mcp_commands, "serve", "启动本地缓存 stdio 服务")
    skill = _command(commands, "skill", "研究代理手册")
    skill_commands = skill.add_subparsers(dest="skill_command", required=True)
    skill_render = _command(skill_commands, "render", "输出代理手册")
    skill_render.add_argument("--format", choices=("markdown",), default="markdown", help="输出格式")

    web = _command(commands, "web", "只读研究工作台")
    web_commands = web.add_subparsers(dest="web_command", required=True)
    web_export = _command(web_commands, "export", "导出 HTML 或 JSON",
                          example="goratio web export --output report.html")
    _add_source_options(web_export, period="10y")
    web_export.add_argument("--output", metavar="PATH", help="保存 HTML 文件（缺省输出到标准输出）")
    web_export.add_argument("--force", action="store_true", help="替换已有 HTML 文件（需指定 --output）")
    web_export.add_argument("--json", action="store_true", dest="as_json",
                            help="标准输出仅含 JSON，--output 另存 HTML")
    web_serve = _command(web_commands, "serve", "启动本地工作台")
    _add_source_options(web_serve, period="10y")
    web_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 %(default)s）")
    web_serve.add_argument("--port", type=_port_number, default=8765,
                           help="监听端口，0 自动分配（默认 %(default)s）")

    factor = _command(commands, "factor", "预注册双因子")
    factor_commands = factor.add_subparsers(dest="factor_command", required=True)
    factor_status = _command(factor_commands, "status", "当前因子快照")
    _add_source_options(factor_status, period="5y")
    _add_json(factor_status)
    factor_status.add_argument("--variant", choices=("a", "b"), default="a",
                              help="a 估值与趋势（默认），b 机会与结构")
    return parser


def _format_number(value, digits=4) -> str:
    return "数据不足" if value is None else f"{value:.{digits}f}"


def _format_percent(value, *, points: bool = False) -> str:
    if value is None:
        return "数据不足"
    return f"{value * 100:.2f} 个百分点" if points else f"{value:.2%}"


def _json_text(payload, *, pretty: bool = True) -> str:
    return json.dumps(
        payload, ensure_ascii=False, indent=2 if pretty else None,
        sort_keys=pretty, allow_nan=False,
    ) + "\n"


def _is_imported(loaded: LoadedData) -> bool:
    return "user_csv" in (loaded.provenance, loaded.cache_origin)


def _source_text(loaded: LoadedData) -> str:
    source = loaded.raw.source
    if _is_imported(loaded):
        return f"数据来源：自有 CSV（{source.source_id} 缓存）"
    return f"数据来源：{source.name}（{source.source_id} / {status_label(loaded.provenance)}）"


def _market_metadata(result) -> dict:
    return {
        key: result[key]
        for key in (
            "source", "as_of", "price_basis", "requested_period", "actual_period",
            "observation_count", "data_quality", "risk_flags", "snapshot_sha256", "method_limitations",
        )
    }


def _market_context(result, loaded: LoadedData) -> list[str]:
    quality = result["data_quality"]
    first, last = result["actual_period"]
    basis_label = "导入时约定的价格口径" if _is_imported(loaded) else "价格口径"
    return [
        _source_text(loaded),
        f"{basis_label}：{result['price_basis']}",
        f"实际共同样本：{first} 至 {last}，{result['observation_count']} 条，跨度 {result['span_days']} 天",
        f"质量状态：{status_label(quality['status'])}；"
        f"样本覆盖门槛：{'满足' if quality['evidence_eligible'] else '未满足'}",
    ]


def _risk_text(flags) -> str:
    return "、".join(status_label(flag) for flag in flags) or "无"


def _gate_text(value) -> str:
    return "通过" if value is True else "未通过" if value is False else "无法评估"


def _render_text(result, command: str, loaded: LoadedData) -> str:
    ratio = result["ratio"]
    quality = result["data_quality"]
    unavailable = set(ratio.get("unavailable_fields", ()))
    def number(field, digits=4):
        return "无法评估（数值超限）" if field in unavailable else _format_number(ratio[field], digits)
    def percent(field):
        return "无法评估（数值超限）" if field in unavailable else _format_percent(ratio[field])
    lines = _market_context(result, loaded) + [
        f"标的：{result['instruments']['gold']['contract']} / {result['instruments']['oil']['contract']}",
        (
            f"最新收盘：黄金 {number('gold_close', 2)}，"
            f"原油 {number('oil_close', 2)}，"
            f"金油比 {number('ratio')}"
        ),
        (
            f"5 年滚动中枢：{number('rolling_center')}；"
            f"偏离度：{percent('deviation')}；"
            f"历史分位：{percent('historical_percentile')}"
        ),
    ]
    if command == "analyze":
        lines.append("预注册检验：")
        for hypothesis, status in result["evidence_status"].items():
            lines.append(f"  {hypothesis}：{status_label(status)}")
        stability = status_label(result["stability_diagnostic"]["status"])
        lines.append(f"结构稳定性：{stability}（实验诊断）")
        for horizon, evidence in result["conditional_forward_returns"][
            "horizons"
        ].items():
            conditional = evidence["out_of_sample"]["conditional"]
            difference = evidence["out_of_sample"]["difference"]
            lines.append(
                f"  {horizon} 交易日：样本外低状态 {conditional['sample_count']} 条；"
                f"相对基线收益率差 {_format_percent(difference['mean'], points=True)}；"
                f"结论 {status_label(evidence['evidence_status'])}"
            )
    else:
        lines.append(f"证据状态：{status_label(result['evidence_status']['overall'])}")
    if quality["warnings"]:
        lines.append("数据提示：" + "；".join(quality["warnings"]))
    lines.append("风险标记：" + _risk_text(result["risk_flags"]))
    lines.append("方法局限：" + "；".join(result["method_limitations"]))
    lines.append("声明：" + result["disclaimer"])
    return "\n".join(lines)


def _attach_cached_replication(
    loader: DataLoader,
    loaded: LoadedData,
    period: str,
    completed_before: date,
    primary_research,
) -> None:
    flags = primary_research["risk_flags"]
    csv_flag = "cross_source_replication_unverified_csv_origin"
    if _is_imported(loaded):
        flags.append(csv_flag)
        return
    source_id = loaded.raw.source.source_id
    other_source = "yahoo_futures" if source_id == "cn_public" else "cn_public"
    try:
        cached = loader.cache.load(other_source)
        if cached.provenance == "user_csv":
            flags.append(csv_flag)
            return
        secondary_data = prepare_market_data(
            cached.raw,
            period=period,
            completed_before=completed_before,
            provenance="cache",
            cache_stale=cached.stale,
        )
    except (CacheError, DataQualityError):
        return
    secondary_research = run_research(secondary_data)
    comparison = compare_source_results(
        primary_research,
        secondary_research,
        source_id,
        other_source,
    )
    primary_research["replication"]["cross_source_status"] = comparison[
        "status"
    ]
    primary_research["replication"]["cross_source_comparison"] = comparison
    hypothesis = "H4_cross_time_and_source_replication"
    primary_research["evidence_status"][hypothesis] = comparison["status"]
    primary_research["unpassed_hypotheses"] = [
        name
        for name, status in primary_research["evidence_status"].items()
        if status != "supported"
    ]
    if "cross_source_replication_not_assessed" in flags:
        flags.remove("cross_source_replication_not_assessed")
    if comparison["status"] == UNAVAILABLE_STATUS:
        flags.append("cross_source_replication_unavailable")
        if "unrepresentable_numeric_result" not in flags:
            flags.append("unrepresentable_numeric_result")
    elif comparison["status"] != "supported":
        flags.append("cross_source_replication_not_reproduced")
    if cached.stale:
        flags.append("secondary_source_cache_stale")


def _progress(stderr: TextIO, message: str) -> None:
    if stderr.isatty():
        stderr.write(message + "\n")
        stderr.flush()


def _prepare_prices(loaded: LoadedData, period: str, completed_before: date) -> PreparedMarketData:
    return prepare_market_data(
        loaded.raw,
        period=period,
        completed_before=completed_before,
        provenance=loaded.provenance,
        cache_stale=loaded.cache_stale,
    )


def _load_source(args, loader: DataLoader, stderr: TextIO) -> LoadedData:
    if not args.cache_only:
        _progress(stderr, f"正在获取 {args.source} 的黄金与原油日线…")
    return loader.load(args.source, timeout=args.timeout, cache_only=args.cache_only)


def _prepare_source(args, loaded: LoadedData, completed_before: date) -> PreparedMarketData:
    try:
        return _prepare_prices(loaded, args.period, completed_before)
    except DataQualityError as exc:
        raise DataQualityError(
            f"{args.source} {exc}。请检查来源快照，或运行 "
            f"goratio update --source {args.source} --import-csv prices.csv 导入自有数据"
        ) from exc


def _load_prices(args, loader: DataLoader, completed_before: date, stderr: TextIO):
    loaded = _load_source(args, loader, stderr)
    return loaded, _prepare_source(args, loaded, completed_before)


def _loaded_user_csv(raw: RawMarketData) -> LoadedData:
    return LoadedData(
        raw=raw,
        provenance="user_csv",
        cache_origin=None,
        cache_age_hours=0.0,
        cache_stale=False,
        snapshot_sha256=raw_data_hash(raw),
        warnings=("数据来自用户自有 CSV，来源权利与口径由用户确认",),
    )


def _run_update(args, loader: DataLoader, completed_before: date, stdout: TextIO, stderr: TextIO) -> int:
    importing = args.import_csv is not None
    try:
        if importing:
            _progress(stderr, f"正在读取与校验 CSV：{args.import_csv}")
            raw = import_standard_csv(
                Path(args.import_csv), loader.provider_metadata(args.source),
                retrieved_at=datetime.now(timezone.utc),
            )
            loaded = _loaded_user_csv(raw)
        else:
            _progress(stderr, f"正在获取 {args.source} 的黄金与原油日线…")
            loaded = loader.update(args.source, timeout=args.timeout)
        prepared = _prepare_prices(loaded, "10y", completed_before)
        if importing and any(not (0 < point.ratio < math.inf) for point in prepared.history.points):
            raise DataQualityError("金油比超出可表示范围")
        result = build_result(loaded, prepared)
        if importing and result["ratio"].get("numeric_status") == UNAVAILABLE_STATUS:
            raise DataQualityError("当前比值统计超出可表示范围")
        result["operation"] = "cache_updated"
        json_output = _json_text(result)
    except (DataQualityError, ValueError) as exc:
        if importing:
            raise ValueError(
                f"导入 {args.import_csv} 失败：{exc}。请核对交易日期及两列收盘价；原缓存未改变"
            ) from exc
        raise
    except ProviderError as exc:
        raise ProviderError(
            f"刷新 {args.source} 失败：{exc}。已有缓存可用 "
            f"goratio now --source {args.source} --cache-only 查看"
        ) from exc

    if importing:
        cache_path = loader.cache.write(loaded.raw, provenance="user_csv")
        operation = f"已导入自有 CSV {args.import_csv}"
    else:
        cache_path = loader.cache.path_for(args.source)
        operation = "已刷新在线数据"
    if args.as_json:
        stdout.write(json_output)
    else:
        stdout.write(f"{operation}，缓存已保存到 {cache_path.absolute()}\n")
        stdout.write(_render_text(result, args.command, loaded) + "\n")
    return 0


def _existing_export(path: Path) -> ValueError:
    return ValueError(f"HTML 输出文件已存在：{path}。请选择其他路径，或使用 --force 替换")


def _check_export_path(output: str, *, force: bool) -> Path:
    path = Path(output).absolute()
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        pass
    else:
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            raise ValueError(f"HTML 输出路径须指向普通文件：{path}。请选择文件路径")
        if not force:
            raise _existing_export(path)
    if not os.path.basename(output) or not path.parent.is_dir():
        raise ValueError(f"HTML 输出需指向已有目录中的文件：{path}")
    if not os.access(path.parent, os.W_OK | os.X_OK):
        raise ValueError(f"HTML 输出目录不可写：{path.parent}。请选择可写目录")
    return path


def _write_exclusive(path: Path, content: str) -> None:
    created = None
    try:
        with path.open("x", encoding="utf-8") as handle:
            created = os.fstat(handle.fileno())
            handle.write(content)
    except BaseException:
        if created is not None:
            try:
                if os.path.samestat(path.lstat(), created):
                    path.unlink()
            except FileNotFoundError:
                pass
        raise


def _write_export(path: Path, html: str, *, force: bool) -> None:
    temporary = None
    try:
        if not force:
            try:
                _write_exclusive(path, html)
            except FileExistsError as exc:
                raise _existing_export(path) from exc
            return
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=".goratio-", suffix=".tmp",
            dir=path.parent, delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(html)
        os.replace(temporary, path)
    except OSError as exc:
        raise ValueError(f"无法写入 HTML {path}：{exc}。请检查路径和目录权限") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _dashboard_series(raw: RawMarketData, prepared: PreparedMarketData) -> dict:
    """Build the chart and attribution from the same observations and known gaps."""
    points = prepared.selected.points[-DASHBOARD_POINT_LIMIT:]
    first, last = points[0].date, points[-1].date
    break_dates = set()
    for records, validated in (
        (raw.gold_records, prepared.gold),
        (raw.oil_records, prepared.oil),
    ):
        # Validation already resolved duplicates for each instrument independently.
        valid_days = {point.date for point in validated.points}
        for record in records:
            try:
                day = date.fromisoformat(str(record.get("date")))
            except ValueError:
                continue
            if first < day < last and day not in valid_days:
                break_dates.add(day)
    return {
        "series": [
            {"date": point.date.isoformat(),
             "ratio": point.ratio if 0 < point.ratio < math.inf else None}
            for point in points
        ],
        "series_break_dates": [day.isoformat() for day in sorted(break_dates)],
        "attribution": build_attribution(points, break_dates),
    }


def _dashboard_payload_factory(args, loader: DataLoader, today, stderr: TextIO):
    previous = None
    prepared_for = None
    prepared = None
    series = None

    def load_payload():
        nonlocal previous, prepared_for, prepared, series
        completed_before = today()
        loaded = _load_source(args, loader, stderr)
        # CacheStore still verifies the current file on every request. Only
        # reuse audited observations for that verified snapshot and cutoff.
        key = (loaded.snapshot_sha256, completed_before, loaded.provenance, loaded.cache_stale)
        if key != prepared_for:
            refreshed = _prepare_source(args, loaded, completed_before)
            series = _dashboard_series(loaded.raw, refreshed)
            prepared, prepared_for = refreshed, key
        market = build_result(loaded, prepared)
        history = prepared.history.points
        if previous is None or history != previous[0]:
            previous = (history, generate_v2_overview(prepared), factor_snapshot(prepared))
        _, overview, factor = previous
        return {
            "schema_version": "goratio-web-v1",
            "source_id": prepared.source.source_id,
            **_market_metadata(market),
            "ratio": market["ratio"],
            **series,
            "factor": factor,
            "evidence": overview["formal"]["evidence"],
            "overview": overview,
        }

    return load_payload


def _run_web(args, loader: DataLoader, today, stdout: TextIO, stderr: TextIO) -> int:
    make_payload = _dashboard_payload_factory(args, loader, today, stderr)
    if args.web_command == "serve":
        def on_start(bound_host, bound_port):
            host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bound_host, bound_host)
            address = f"[{host}]" if ":" in host else host
            stderr.write(f"工作台地址：http://{address}:{bound_port}/（按 Ctrl+C 停止）\n")
            stderr.flush()

        try:
            serve_dashboard(
                payload_factory=make_payload, host=args.host, port=args.port,
                source_id=args.source, period=args.period, cache_only=args.cache_only,
                on_start=on_start,
            )
        except OSError as exc:
            raise ValueError(
                f"无法监听 {args.host}:{args.port}：{exc}。请检查 --host 或使用 --port 0 自动分配端口"
            ) from exc
        return 0

    if args.force and args.output is None:
        raise ValueError("--force 需与 --output 同时使用")
    path = _check_export_path(args.output, force=args.force) if args.output is not None else None
    payload = make_payload()
    json_output = _json_text({**payload, "html_path": args.output}, pretty=False) if args.as_json else None
    if path is not None:
        _write_export(path, render_dashboard_html(payload), force=args.force)
        _progress(stderr, f"已导出 HTML：{path}")
    elif not args.as_json:
        stdout.write(render_dashboard_html(payload) + "\n")
    if json_output is not None:
        stdout.write(json_output)
    return 0


def _run_v2_report(args, loaded: LoadedData, prepared: PreparedMarketData, stdout: TextIO) -> int:
    if args.command == "overview":
        report = generate_v2_overview(prepared)
        formal = report["formal"]
    elif args.command == "formal":
        report = generate_v2_formal_report(
            prepared, cost_bps=args.cost_bps, roll_cost_bps=args.roll_cost_bps,
        )
        formal = report
    else:
        report = run_v2_evidence_bundle(
            prepared, cost_bps=args.cost_bps, roll_cost_bps=args.roll_cost_bps,
        )
        formal = None

    market = build_result(loaded, prepared)
    if args.as_json:
        stdout.write(_json_text({**report, **_market_metadata(market)}))
        return 0

    lines = _market_context(market, loaded)
    lines.append(f"行情截至：{market['as_of']}；快照取得时间：{market['data_quality']['cache']['retrieved_at']}")
    lines.append(f"协议：{report['protocol']}")
    if formal is not None:
        lines.append(f"报告生成时间：{formal['generated_at']}")
        lines.append(f"总体状态：{status_label(formal['overall_status'])}")
        costs = formal["parameters"]
    else:
        costs = next(iter(report["horizons"].values()))["gates"]
    lines.append(
        f"事件研究门槛扣除往返成本 {costs['cost_bps']:g} 基点。"
        f"T+1 诊断回测另计换月成本 {costs['roll_cost_bps']:g} 基点。"
    )
    if args.command == "formal":
        for horizon, status in formal["horizon_status"].items():
            lines.append(f"  {horizon} 交易日：{status_label(status)}")
    elif args.command == "evidence":
        for horizon, result in report["horizons"].items():
            gates = result["gates"]
            lines.append(
                f"  {horizon} 交易日：{status_label(result['evidence_status'])}，"
                f"样本外事件 {gates['out_of_sample_episode_count']} 个，"
                f"扣往返成本后均值 {_format_percent(gates['out_of_sample_mean_net_return'])}"
            )
    if market["data_quality"]["warnings"]:
        lines.append("数据提示：" + "；".join(market["data_quality"]["warnings"]))
    stdout.write("\n".join(lines) + "\n")
    return 0


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    loader: Optional[DataLoader] = None,
    today=date.today,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
    stdin: TextIO = sys.stdin,
) -> int:
    try:
        args = build_parser().parse_args(argv)
        loader = loader or DataLoader()
        if args.command == "web":
            return _run_web(args, loader, today, stdout, stderr)
        completed_before = today()
        if args.command == "contracts":
            _progress(stderr, f"正在读取合约 CSV：{args.csv}")
        if args.command == "contracts" and args.contracts_command == "backtest":
            raw = contract_csv_to_raw_market_data(
                args.csv,
                roll_adjusted=bool(args.roll_adjusted),
            )
            prepared = prepare_market_data(
                raw,
                period="10y",
                completed_before=completed_before,
                provenance="user_contract_csv",
                cache_stale=False,
            )
            report = run_episode_cost_backtest(
                prepared,
                horizon=args.horizon,
                round_trip_cost_bps=args.cost_bps,
                t1_close_execution=True,
                roll_cost_bps=args.roll_cost_bps,
            )
            report["source_id"] = raw.source.source_id
            report["price_basis"] = raw.source.price_basis
            if args.as_json:
                stdout.write(_json_text(report))
            else:
                stdout.write(
                    f"合约 CSV 回测：{report['source_id']}；"
                    f"换月无跳空调整：{'启用' if args.roll_adjusted else '关闭'}\n"
                    f"T+1 收盘回测扣除往返 {args.cost_bps:g} 基点与换月 {args.roll_cost_bps:g} 基点\n"
                    f"交易数：{report['trade_count']}；平均净收益："
                    f"{_format_percent(report['metrics']['mean_net_return'])}\n"
                )
            return 0
        if args.command == "contracts" and args.contracts_command == "portfolio":
            records = read_contract_csv(args.csv)
            raw = contract_csv_to_raw_market_data(args.csv)
            prepared = prepare_market_data(
                raw,
                period="10y",
                completed_before=completed_before,
                provenance="user_contract_csv",
                cache_stale=False,
            )
            episodes = build_forward_episodes(
                prepared.history.points,
                prepared.selected.points,
                horizon=args.horizon,
            )
            report = summarize_batch_portfolio(
                records,
                episodes,
                direction=args.direction,
                lots=args.lots,
                initial_capital=args.initial_capital,
            )
            if args.as_json:
                stdout.write(_json_text(report))
            else:
                stdout.write(
                    f"合约 CSV 批量组合：episode {report['simulation']['episode_count']}；"
                    f"最终权益 {_format_number(report['equity']['final_equity'], 2)}\n"
                )
            return 0
        if args.command == "contracts" and args.contracts_command == "net-backtest":
            records = read_contract_csv(args.csv)
            raw = contract_csv_to_raw_market_data(args.csv)
            prepared = prepare_market_data(
                raw,
                period="10y",
                completed_before=completed_before,
                provenance="user_contract_csv",
                cache_stale=False,
            )
            episodes = build_forward_episodes(
                prepared.history.points,
                prepared.selected.points,
                horizon=args.horizon,
            )
            report = run_contract_episode_net_backtest(
                records,
                episodes,
                cost_bps=args.cost_bps,
                execution=args.execution,
            )
            if args.as_json:
                stdout.write(_json_text(report))
            else:
                stdout.write(
                    f"合约 CSV T+1 {args.execution} 净收益回测：episode {report['episode_count']}；"
                    f"成本后均值 {_format_percent(report['mean_net_after_cost_return'])}\n"
                )
            return 0
        if args.command == "contracts" and args.contracts_command == "roll-cost":
            records = read_contract_csv(args.csv)
            report = summarize_roll_costs(records)
            if args.as_json:
                stdout.write(_json_text(report))
            else:
                stdout.write(
                    f"换月事件数：{report['roll_event_count']}；可量化 gap 数："
                    f"{report['measurable_roll_gap_count']}\n"
                )
            return 0
        if args.command == "contracts":
            records = read_contract_csv(args.csv)
            report = build_contract_series(records)
            payload = {
                "schema_version": "goratio-contracts-v1",
                "record_count": len(records),
                "instruments": sorted(report["series"].keys()),
                "roll_event_count": len(report["roll_events"]),
                "series": report["series"],
                "roll_events": report["roll_events"],
            }
            if args.as_json:
                stdout.write(_json_text(payload))
            else:
                stdout.write(
                    f"记录数：{len(records)}\n"
                    f"合约系列：{', '.join(payload['instruments']) or '无'}\n"
                    f"换月事件数：{len(report['roll_events'])}\n"
                )
                for event in report["roll_events"]:
                    stdout.write(
                        f"  {event['date']} {event['symbol']} "
                        f"{event['old_contract']} -> {event['new_contract']}\n"
                    )
            return 0
        if args.command == "doctor":
            report = run_doctor()
            if args.as_json:
                stdout.write(_json_text(report))
            else:
                for check in report["checks"]:
                    status, separator, detail = check["status"].partition(": ")
                    stdout.write(f"  {check['module']}：{status_label(status)}{separator}{detail}\n")
            return 0
        if args.command == "plugin":
            plugins = list_plugins(args.kind)
            if args.as_json:
                stdout.write(_json_text({
                    "api_version": "goratio-plugin-v1", "count": len(plugins), "plugins": plugins,
                }))
            else:
                if not plugins:
                    stdout.write("（无白名单插件）\n")
                else:
                    for plugin in plugins:
                        stdout.write(
                            f"{plugin['plugin_id']}  [{plugin['kind']}] "
                            f"{plugin['name']} v{plugin['version']} "
                            f"{'只读' if plugin['read_only'] else '读写'}\n"
                        )
            return 0
        if args.command == "skill":
            stdout.write(render_skill(getattr(args, "format", "markdown")))
            stdout.write("\n")
            return 0
        if args.command == "mcp":
            mcp_serve(loader, stdin=stdin, stdout=stdout)
            return 0
        if args.command == "factor":
            loaded, prepared = _load_prices(args, loader, completed_before, stderr)
            snapshot = (
                factor_snapshot(prepared)
                if getattr(args, "variant", "a") == "a"
                else factor_snapshot_variant_b(prepared)
            )
            payload = {
                "schema_version": "goratio-factor-v1",
                "protocol": PROTOCOL_V2_SPEC,
                "snapshot": snapshot,
            }
            if args.as_json:
                stdout.write(_json_text(payload))
            else:
                stdout.write(_source_text(loaded) + "\n")
                if snapshot["available"]:
                    valuation = snapshot.get("factors", {}).get(
                        "F1_valuation", snapshot.get("valuation")
                    )
                    stdout.write(
                        f"协议：{snapshot['protocol']}（{status_label(PROTOCOL_V2_SPEC['status'])}）\n"
                        f"变体：{status_label(snapshot.get('variant', 'A_value_plus_trend'))}\n"
                        f"数据截至：{snapshot['as_of']}\n"
                        f"F1 估值分位：{_format_percent(valuation['percentile'])}"
                        f"（{status_label(valuation['zone'])}）\n"
                    )
                    if "F2_trend_confirmation" in snapshot.get("factors", {}):
                        trend = snapshot["factors"]["F2_trend_confirmation"]
                        stdout.write(
                            f"F2 黄金 252 日动量：{_format_percent(trend['gold_252d_momentum'])}；"
                            f"比值 252 日动量：{_format_percent(trend['ratio_252d_momentum'])}\n"
                        )
                    if "stability" in snapshot:
                        stability = snapshot["stability"]
                        stdout.write(
                            f"结构稳定性：{status_label(stability['state'])}"
                            f"（中位数偏移 z 值 {_format_number(stability['median_shift_z'])}）\n"
                        )
                    stdout.write(
                        f"研究状态：{status_label(snapshot['research_state'])}\n"
                        "仅供统计研究，不构成投资建议。\n"
                    )
                else:
                    stdout.write(
                        f"协议：{PROTOCOL_V2_SPEC['id']}；状态不可用：{status_label(snapshot['reason'])}\n"
                    )
            return 0
        if args.command == "governance":
            report = freeze_checklist()
            if args.as_json:
                stdout.write(_json_text(report))
            else:
                stdout.write(
                    f"协议：{report['protocol_id']}；外部评审：{'完成' if report['external_review'] else '待评审'}；"
                    f"日期戳签名：{'已签名' if report['date_stamp_signed'] else '待签名'}\n"
                )
            return 0
        if args.command == "update":
            return _run_update(args, loader, completed_before, stdout, stderr)
        loaded, prepared = _load_prices(args, loader, completed_before, stderr)
        if args.command == "tradability":
            report = build_tradability_report(
                loaded.raw,
                prepared,
                usd_cny=getattr(args, "usdcny", None),
            )
            if args.as_json:
                stdout.write(_json_text(report))
            else:
                current = report.get("current_expression")
                expression = current["cl_contracts_per_one_gc_notional"] if current else None
                stdout.write(
                    f"{_source_text(loaded)}\n"
                    f"合约规格：黄金 1 手 {report['contracts']['gold']['contract_multiplier']} 盎司；"
                    f"原油 1 手 {report['contracts']['oil']['contract_multiplier']} 桶\n"
                    f"当前比值名义对应：1 手 GC ≈ {_format_number(expression)} 手 CL（含小数，非真实整数手）\n"
                    f"负油价事件数：{len(report['negative_price_events'])} 个；"
                    f"USD/CNY：{'已提供' if report['renminbi_disclosure']['usdcny_data_loaded'] else '未提供'}\n"
                    f"局限：未提供真实换月日历/持仓量/开盘价，详见 JSON\n"
                )
            return 0
        if args.command == "backtest":
            report = run_episode_cost_backtest(
                prepared,
                horizon=args.horizon,
                round_trip_cost_bps=args.cost_bps,
                t1_close_execution=getattr(args, "t1_close", False),
                roll_cost_bps=getattr(args, "roll_cost_bps", 0.0),
            )
            if args.as_json:
                stdout.write(_json_text(report))
            else:
                stdout.write(
                    f"{_source_text(loaded)}\n"
                    f"期限：{args.horizon} 共同交易日；执行价格：{'T+1 收盘' if args.t1_close else '信号日收盘'}\n"
                    f"每笔扣除往返成本 {args.cost_bps:g} 基点与换月成本 {args.roll_cost_bps:g} 基点\n"
                    f"交易数：{report['trade_count']}；平均净收益："
                    f"{'无法评估（数值超限）' if report.get('numeric_status') == UNAVAILABLE_STATUS else _format_percent(report['metrics']['mean_net_return'])}\n"
                    f"风险门槛：最小交易数{_gate_text(report['risk_gates']['minimum_trade_count_passed'])}，"
                    f"成本后正收益{_gate_text(report['risk_gates']['cost_adjusted_positive_passed'])}\n"
                    f"风险标记：{_risk_text(report['risk_flags'])}\n"
                    f"说明：诊断回测，非冻结协议证据；不构成投资建议\n"
                )
            return 0
        if args.command == "episode-study":
            study = run_episode_evidence_bundle(prepared)
            if args.as_json:
                stdout.write(_json_text(study))
            else:
                stdout.write(
                    f"{_source_text(loaded)}\n"
                    f"episode 级样本外事件研究诊断（协议 v2 前置）\n"
                )
                for horizon, report in study["horizons"].items():
                    out = report["out_of_sample"]["conditional_episodes"]
                    stdout.write(
                        f"  {horizon} 交易日：样本外 episode {out['sample_count']} 个；"
                        f"平均收益 {_format_percent(out['mean'])}；"
                        f"结论 {status_label(report['evidence_status'])}\n"
                    )
            return 0
        if args.command == "stress":
            report = tail_stress_report(loaded.raw, prepared)
            if args.as_json:
                stdout.write(_json_text(report))
            else:
                stdout.write(
                    f"{_source_text(loaded)}\n"
                    f"分析窗口：{report['analysis_window']['first']} 至 "
                    f"{report['analysis_window']['last']}\n"
                    f"非正价格事件数：{report['non_positive_event_count']}\n"
                )
                for event in report["events"]:
                    stdout.write(
                        f"  {event['date']} {event['symbol']} 收盘价 {event['close']}，"
                        f"{'在研究窗口内' if event['in_analysis_window'] else '在研究窗口外'}\n"
                    )
            return 0
        if args.command in {"overview", "formal", "evidence"}:
            return _run_v2_report(args, loaded, prepared, stdout)
        if args.command == "episode":
            episodes = build_forward_episodes(
                prepared.history.points,
                prepared.selected.points,
                horizon=args.horizon,
            )
            summary = summarize_episode_research(
                prepared.history.points,
                prepared.selected.points,
                horizon=args.horizon,
            )
            split_date = chronological_split_date(prepared.selected.points)
            split = split_episode_counts(
                episodes,
                split_date=split_date,
                horizon=args.horizon,
            )
            payload = {
                "schema_version": "goratio-episode-v1",
                "protocol_version": "diagnostic-not-preregistered",
                "as_of": prepared.selected.points[-1].date.isoformat(),
                "source_id": prepared.source.source_id,
                "period": prepared.requested_period,
                "observation_count": prepared.observation_count,
                "split": split,
                "episode_study": summary,
            }
            if args.as_json:
                stdout.write(_json_text(payload))
            else:
                daily = summary["daily_low_state_event_count"]
                episode_count = summary["episode_count"]
                mean_episode = summary["episode_returns"]["mean"]
                stdout.write(
                    f"{_source_text(loaded)}\n"
                    f"实际共同样本：{prepared.actual_period[0]} 至 {prepared.actual_period[1]}；"
                    f"{prepared.observation_count} 条\n"
                    f"期限 {args.horizon} 共同交易日：日频低状态事件 {daily} 个；"
                    f"压缩为 episode {episode_count} 个\n"
                    f"episode 平均远期收益：{_format_percent(mean_episode)}；"
                    f"样本外 episode {split['out_of_sample_episodes']} 个\n"
                    f"说明：episode 诊断尚未预注册为正式证据协议\n"
                )
            return 0
        research = None
        if args.command == "analyze":
            research = run_research(prepared)
            _attach_cached_replication(loader, loaded, args.period, completed_before, research)
        result = build_result(loaded, prepared, research=research)
        if args.as_json:
            stdout.write(_json_text(result))
        else:
            stdout.write(_render_text(result, args.command, loaded) + "\n")
        return 0
    except KeyboardInterrupt:
        stderr.write("\n已取消（Ctrl+C）\n")
        return 130
    except (
        OSError,
        CacheError,
        DataQualityError,
        DataUnavailableError,
        ProviderError,
        ValueError,
    ) as exc:
        if isinstance(exc, ValueError) and "Out of range float values" in str(exc):
            stderr.write("错误：研究计算超出数值范围，未形成结论。请核对输入价格。\n")
        else:
            stderr.write(f"错误：{exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
