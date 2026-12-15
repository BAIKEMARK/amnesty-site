#!/usr/bin/env python3
"""抓 B 站评论与私信里申请赦免的人，合并进名册并重新打包站点。

用法：
    python amnesty-site/refresh.py --fetch                 # 增量：每个内容翻到上次水位就停
    python amnesty-site/refresh.py --fetch --full          # 全量重抓（约 70 分钟，每周对账用）
    python amnesty-site/refresh.py --fetch --no-private    # 本轮不抓私信
    python amnesty-site/refresh.py --source 某评论.csv     # 离线：导入已有 CSV
    python amnesty-site/refresh.py --fetch --dry-run       # 只报告会新增多少人，不写任何文件

水位与语境写在 site/crawl-state.json：水位只按根评论的时间推进，且只在
data.json 落盘成功之后才前进，所以中途失败下一轮会重抓同一段（靠 merge 去重），
不会漏也不会重复。失败时保留上一次的数据，只把 status.json 的 result 写成
failed，站点不会空白。单个内容被风控（HTTP 412）拦下时不再整轮作废：
失败明细记进 status.json 的 contentErrors、result 写成 partial，其余内容照常
合并发布；失败内容的水位不动，下一轮重抓。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

SITE_DIR = Path(__file__).resolve().parent
REPO_DIR = SITE_DIR.parent
SITE = SITE_DIR / "site"
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(SITE))
sys.path.insert(0, str(SITE_DIR))

import judge  # noqa: E402
from comment_batch import filter_comments, normalize_keywords  # noqa: E402
from comment_csv import read_reviewed, write_comments  # noqa: E402
from import_comments import is_placeholder_name, load_data, merge_rows, output_payload  # noqa: E402

DATA_PATH = SITE / "data.json"
EXCLUDE_PATH = SITE / "exclude.json"
STATUS_PATH = SITE / "status.json"
CRAWL_STATE_PATH = SITE / "crawl-state.json"
PRIVATE_CHANNEL = "私信"
DEFAULT_KEYWORDS = ["赦免"]
# 站点抓取用的评论请求间隔（秒）。比主 Agent 的 0.2 秒略慢；真正撞上 412 时
# 由 BilibiliClient 自适应放大间隔（最多 8 倍），平时不无谓拖慢全量对账。
COMMENT_REQUEST_INTERVAL = 0.3
# 连续这么多内容抓取失败就提前收尾，把已抓到的合并发布，避免整轮被拖到超时。
MAX_CONSECUTIVE_CONTENT_FAILURES = 3
# 单轮抓评论最多用这么久（分钟）。workflow 150 分钟强杀后什么都不会提交，
# 到点就收尾发布，剩下的下一轮接着抓；余量留给判定、头像和打包。
MAX_FETCH_MINUTES = 100
CHINA_TIME = timezone(timedelta(hours=8))


def now() -> datetime:
    return datetime.now(CHINA_TIME)


def load_exclude(path: Path = EXCLUDE_PATH) -> list[str]:
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        return [str(item) for item in payload]
    return [str(item) for item in payload.get("uids", [])]


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def write_status(path: Path, **fields: Any) -> dict[str, Any]:
    previous: dict[str, Any] = {}
    if path.exists():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            previous = {}
    payload = {**previous, **fields, "checkedAt": now().isoformat(timespec="seconds")}
    if payload.get("result") in {"ok", "partial"}:
        # partial 也确实合并并发布了新数据，updatedAt 照常前进。
        payload["updatedAt"] = payload["checkedAt"]
    write_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return payload


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def fetch_rows(
    *,
    watermarks: dict[str, int] | None = None,
    thread_window_seconds: int = 86_400,
    private_window_minutes: int = 180,
    private_limit: int = 2000,
    include_private: bool = True,
    time_budget_seconds: float = 0,
    full_history: dict[str, int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int] | None, dict[str, Any]]:
    """抓评论（可增量）+ 近期私信。返回（行, 新水位, 统计）。"""
    from bilibili import BilibiliClient, BilibiliError
    from config import Settings

    settings = Settings.load()
    # 读评论只要有登录态即可；bili_jct 是写操作的 csrf，抓取用不到。
    if not settings.bili_sessdata:
        raise BilibiliError("缺少 B 站凭据：至少需要 SESSDATA")

    def progress(channel: str, completed: int, total: int, count: int) -> None:
        print(f"[抓取] {channel} {completed}/{total}，累计 {count} 条评论", flush=True)

    # 评论接口的风控按请求量记分：放慢节奏，比事后重试划算。
    client = BilibiliClient(
        settings,
        comment_request_interval=COMMENT_REQUEST_INTERVAL,
        max_consecutive_content_failures=MAX_CONSECUTIVE_CONTENT_FAILURES,
    )
    rows = client.export_owned_comments(
        progress=progress,
        watermarks=watermarks,
        thread_refresh_seconds=thread_window_seconds,
        time_budget_seconds=time_budget_seconds,
        full_history=full_history,
    )
    new_watermarks = dict(client.last_watermarks)
    meta: dict[str, Any] = {
        "incremental": watermarks is not None,
        "commentRows": len(rows),
        "changedContents": client.last_watermark_updates,
        # status.json 会沿用上一轮字段，这里每轮写默认值，免得旧的报错一直挂着。
        "cutShort": "",
        "contentErrors": [],
        "contentFailed": 0,
    }
    if full_history is not None:
        meta["fullHistory"] = dict(client.last_full_history)
    truncations = [info for info in client.last_truncations.values() if info.get("kind") == "content"]
    if truncations:
        meta["truncatedContents"] = len(truncations)
        meta["truncatedList"] = truncations
        lost = sum(max(0, int(i.get("declared") or 0) - int(i.get("got") or 0)) for i in truncations)
        meta["truncatedMissing"] = lost
        print(f"[抓取] {len(truncations)} 个内容撞上平台分页上限，接口最多只给到这里（合计差 {lost} 条）")
        for info in truncations:
            print(f"        {info.get('channel')} {info.get('oid')}: 拿到 {info.get('got')} / 声明 {info.get('declared')}")
    print(f"[抓取] 本轮拿到 {len(rows)} 条评论，水位有更新的内容 {client.last_watermark_updates} 个")
    if client.last_content_errors:
        meta["contentErrors"] = list(client.last_content_errors)
        meta["contentFailed"] = len(client.last_content_errors)
        print(f"[抓取] {len(client.last_content_errors)} 个内容未完成，已记入 status.json；"
              "这些内容的水位不动，下一轮重抓")
        for item in client.last_content_errors[:10]:
            print(f"        {item.get('channel', '')} {item.get('oid', '')}: {item.get('error', '')}")
    if client.last_round_cut_short:
        meta["cutShort"] = client.last_round_cut_short
        print(f"[抓取] {client.last_round_cut_short}：已抓到的照常合并发布，剩下的下一轮重抓")

    if include_private and settings.bili_user_id:
        try:
            private = client.export_private_messages(
                since_minutes=private_window_minutes, limit=private_limit
            )
            print(f"[私信] 近 {private_window_minutes} 分钟收到 {len(private)} 条文字私信")
            rows.extend(private)
            meta["privateMessages"] = len(private)
        except Exception as exc:  # noqa: BLE001 - 私信挂了不该让整轮评论作废
            message = f"{type(exc).__name__}: {exc}"
            print(f"[私信] 抓取失败，本轮跳过：{message}", file=sys.stderr)
            meta["privateError"] = message
    return rows, new_watermarks, meta


def judge_rows(
    rows: list[dict[str, Any]],
    keywords: list[str],
    mode: str,
    config_path: Path | None,
    *,
    extra_scope: Iterable[str] = (),
    rejected_out: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    """按选定口径筛出「在申请加入名单」的评论；同时返回确认过的名单内容键。"""
    if mode == "words":
        return filter_comments(rows, keywords), set()
    from config import Settings

    import judge

    config = judge.load_config(config_path or judge.CONFIG_PATH)
    settings = Settings.load()
    if mode == "jev":
        model = judge.build_jev(settings)
    elif mode == "llm":
        model = judge.build_model(settings)
    else:
        model = None
    public = [row for row in rows if str(row.get("渠道") or "") != PRIVATE_CHANNEL]
    private = [row for row in rows if str(row.get("渠道") or "") == PRIVATE_CHANNEL]

    accepted, stats = judge.select(public, config, mode=mode, model=model,
                                   extra_scope=extra_scope, rejected=rejected_out)
    scope, _ = judge.scope_of(public, config)
    known_scope = {str(key) for key in extra_scope if str(key)} | scope

    if private:
        extra, private_stats = judge.select(
            private, config, mode=mode, model=model,
            require_scope=False,
            context_hint="这是一条私信：发信人单独对 UP 主说，没有同帖语境。",
            rejected=rejected_out,
        )
        accepted.extend(extra)
        stats.update({f"private_{key}": value for key, value in private_stats.items()})
    print(f"判定统计：{stats}")
    return accepted, known_scope


def load_module(name: str, target: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, target)
    if spec is None or spec.loader is None:
        raise SystemExit(f"找不到 {target}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_builder(site: Path):
    """按目录加载站点自己的 build.py，--site-dir 指向副本时也能正确打包。"""
    return load_module("amnesty_site_build", site / "build.py")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="刷新赦免名册数据并重新打包站点")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--fetch", action="store_true", help="在线抓取账号投稿和动态评论")
    source.add_argument("--source", type=Path, help="已有评论 CSV；不联网")
    parser.add_argument("--keyword", action="append", default=None, help="申请关键词，可重复；默认：赦免")
    parser.add_argument("--judge", choices=["jev", "llm", "rules", "words"], default="jev",
                        help="判定口径：jev=规则+同音+Jev 批量判灰区（默认）；llm=OpenAI 兼容模型；rules=灰区全收；words=旧的纯关键词")
    parser.add_argument("--keywords", type=Path, help="判定词表路径（默认 amnesty-site/keywords.json）")
    parser.add_argument("--dry-run", action="store_true", help="只报告差异，不写文件")
    parser.add_argument("--full", action="store_true",
                        help="忽略水位做全量重抓（约 68 分钟）。默认增量：翻到上次水位就停")
    parser.add_argument("--max-fetch-minutes", type=float, default=MAX_FETCH_MINUTES,
                        help=f"抓评论的时间上限（分钟，0=不限；默认 {MAX_FETCH_MINUTES}）")
    parser.add_argument("--thread-window-hours", type=float, default=24,
                        help="增量时，水位之前多少小时内仍重扫楼中楼（默认 24 小时）")
    parser.add_argument("--private-window-minutes", type=int, default=180,
                        help="只扫最近这么多分钟内有过消息的私信会话（默认 180）")
    parser.add_argument("--private-limit", type=int, default=2000,
                        help="私信单轮最多取多少条文字消息（默认 2000）")
    parser.add_argument("--no-private", action="store_true", help="本轮不抓私信")
    parser.add_argument("--no-avatars", action="store_true", help="跳过头像补全")
    parser.add_argument("--standalone", action="store_true", help="同时生成离线单文件版")
    parser.add_argument("--site-dir", type=Path, default=SITE, help=f"站点目录（默认：{SITE}）")
    parser.add_argument("--csv-out", type=Path, help="可选：另存本次命中的评论明细")
    args = parser.parse_args(argv)

    site = args.site_dir.resolve()
    data_path = site / "data.json"
    status_path = site / "status.json"
    state_path = site / "crawl-state.json"
    keywords = normalize_keywords(args.keyword if args.keyword is not None else DEFAULT_KEYWORDS)
    excluded = load_exclude(site / "exclude.json")
    started = now()

    crawl_state = load_state(state_path)
    known_scope = [str(key) for key in (crawl_state.get("scope") or [])]
    new_watermarks: dict[str, int] | None = None
    meta: dict[str, Any] = {}

    try:
        if args.fetch:
            watermarks = {} if args.full else {
                str(key): int(value or 0)
                for key, value in (crawl_state.get("contents") or {}).items()
            }
            rows, new_watermarks, meta = fetch_rows(
                watermarks=watermarks,
                thread_window_seconds=int(args.thread_window_hours * 3600),
                private_window_minutes=args.private_window_minutes,
                private_limit=args.private_limit,
                include_private=not args.no_private,
                time_budget_seconds=args.max_fetch_minutes * 60,
                full_history=dict(crawl_state.get("full") or {}) if args.full else None,
            )
        else:
            rows = read_reviewed(args.source)
    except Exception as exc:  # noqa: BLE001 - 任何抓取失败都只记录，不破坏现有数据
        message = f"{type(exc).__name__}: {exc}"
        print(f"抓取失败，保留现有数据：{message}", file=sys.stderr)
        if not args.dry_run:
            write_status(status_path, result="failed", lastError=message)
        return 1

    # 轮换记录存进 crawl-state，不进对外的 status.json；增量轮次原样保留。
    full_history = meta.pop("fullHistory", None) or dict(crawl_state.get("full") or {})

    rejected: list[dict[str, Any]] = []
    matched, scope = judge_rows(
        rows, keywords, args.judge, args.keywords, extra_scope=known_scope,
        rejected_out=rejected,
    )
    if rejected and not args.dry_run:
        # 被拒明细落盘：调判据时直接读这份本地文件重判，不用重抓。
        write_atomic(site / "rejected.json", json.dumps(
            {"updatedAt": now().isoformat(timespec="seconds"), "rows": rejected},
            ensure_ascii=False, indent=1) + "\n")
        print(f"被拒 {len(rejected)} 条已写入 {site / 'rejected.json'}（可复核/重判）")
    data, stats = merge_rows(matched, load_data(data_path), excluded)
    print(
        f"命中评论 {len(matched)} 条；名单 {stats['people']} 人"
        f"（本次新增 {stats['addedPeople']} 人 / {stats['addedComments']} 条），"
        f"排除命中 {stats['skippedExcluded']} 条"
    )

    if args.dry_run:
        return 0

    # 私信会话列表偶尔不给 account_info.name，但 B 站个人卡片 API 可按 UID 补回。
    # 同时修复以前已经入库的占位昵称；查询失败时保留旧值，不影响本轮名单发布。
    placeholders = [person for person in data["people"] if is_placeholder_name(person.get("name"))]
    if placeholders:
        try:
            from config import Settings
            from fetch_avatars import fetch_profile_names

            names, failures = fetch_profile_names(
                (person["id"] for person in placeholders),
                sessdata=Settings.load().bili_sessdata,
            )
            corrected = 0
            for person in placeholders:
                name = names.get(str(person["id"]), "").strip()
                if name and not is_placeholder_name(name):
                    person["name"] = name
                    corrected += 1
            print(f"[昵称] 占位昵称 {len(placeholders)} 个，补全 {corrected} 个，失败 {failures} 个")
        except Exception as exc:  # noqa: BLE001 - name lookup must not stop roster refresh
            print(f"[昵称] 补全跳过：{type(exc).__name__}: {exc}")

    data["version"] = started.strftime("%Y-%m-%d")
    write_atomic(data_path, json.dumps(output_payload(data), ensure_ascii=False, separators=(",", ":")))

    # 水位和语境只在名册落盘之后才前进：中途失败时下一轮还会重抓同一段，
    # 靠 merge_rows 去重，不会漏也不会重复。
    merged_scope = sorted({str(key) for key in known_scope} | {str(key) for key in scope})
    # 合并而不是覆盖：全量轮次里没抓到的内容要保留旧水位，否则下一轮增量会从头重抓。
    contents = {**(crawl_state.get("contents") or {}), **(new_watermarks or {})}
    if contents or merged_scope:
        write_atomic(state_path, json.dumps({
            "version": 1,
            "updatedAt": now().isoformat(timespec="seconds"),
            "contents": contents,
            "scope": merged_scope,
            "full": full_history,
        }, ensure_ascii=False, indent=2) + "\n")

    if args.csv_out:
        write_comments(args.csv_out, matched)

    if not args.no_avatars:
        from config import Settings
        from fetch_avatars import sync_avatars

        # 头像只是外观，任何失败都不该拦住数据落盘与重新打包。
        try:
            # 只取外链 URL，不下载图片；批量接口一次 50 个 UID，需要登录态才能用。
            _, failures = sync_avatars(
                data["people"],
                cache_path=site / "avatars.json",
                sessdata=Settings.load().bili_sessdata,
            )
            if failures:
                print(f"头像补全有 {failures} 个失败，下次会重试")
        except Exception as exc:  # noqa: BLE001
            print(f"[头像] 本轮跳过：{type(exc).__name__}: {exc}")

    # 小游戏题库随名册一起维护；出任何问题都只跳过，不拦站点刷新。
    try:
        games_dir = site.parent / "games"
        if games_dir.joinpath("sync.py").exists():
            games_sync = load_module("amnesty_games_sync", games_dir / "sync.py")
            report = games_sync.sync(data_path, site / "avatars.json", site / "exclude.json", games_dir)
            real_stats, daily_stats = report["real"], report["daily"]
            print(
                f"[小游戏] 新增真人题 {real_stats['admitted']}、待审核 {real_stats['pending']}"
                f"（共 {real_stats['pendingTotal']}）；日题已排到 {daily_stats['scheduledThrough']}"
            )
            for note in daily_stats["warnings"]:
                print(f"[小游戏] 提醒：{note}")
    except Exception as exc:  # noqa: BLE001
        print(f"[小游戏] 本轮跳过：{type(exc).__name__}: {exc}")

    builder = load_builder(site)
    # 站点挂在 /amnesty/ 子路径下，根目录留给门户页（以后加别的子站）。
    builder.build(standalone=False, out=site / "dist", subdir="amnesty")
    builder.write_site_meta(site / "dist")
    home_build = site.parent / "home" / "build_home.py"
    if home_build.exists():
        # 主页失败不影响名单站：抓不到 B 站数据就沿用上一版 bili.json
        try:
            home = load_module("whale_home_build", home_build)
            if args.fetch:
                load_module("whale_home_fetch", home_build.parent / "fetch_bili.py").main()
            home.build(site / "dist")
            print("[主页] 已打包到 dist/index.html")
        except Exception as exc:  # noqa: BLE001
            print(f"[主页] 本轮跳过：{type(exc).__name__}: {exc}")
    mbti_build = site.parent / "mbti" / "build_mbti.py"
    if mbti_build.exists():
        # MBTI 小测验（/mbti/）是纯静态页，失败不影响名单站和主页
        try:
            load_module("whale_mbti_build", mbti_build).build(site / "dist")
            print("[MBTI] 已打包到 dist/mbti/index.html")
        except Exception as exc:  # noqa: BLE001
            print(f"[MBTI] 本轮跳过：{type(exc).__name__}: {exc}")
    if args.standalone:
        builder.build(standalone=True, out=site / "dist-standalone")
    content_errors = list(meta.get("contentErrors") or [])
    result = "partial" if content_errors else "ok"
    if content_errors:
        # 让 Actions 页面直接看到，不点进日志也能发现这轮有内容没抓全。
        for item in content_errors[:10]:
            print(f"::warning::{item.get('channel', '')} {item.get('oid', '')} "
                  f"抓取未完成：{item.get('error', '')}")
    write_status(
        status_path,
        result=result,
        lastError=(f"{len(content_errors)} 个内容抓取未完成，详见 contentErrors" if content_errors else ""),
        people=stats["people"],
        comments=stats["comments"],
        addedPeople=stats["addedPeople"],
        addedComments=stats["addedComments"],
        excluded=len(excluded),
        source="fetch" if args.fetch else "csv",
        keywords=keywords,
        **meta,
        durationSeconds=round((now() - started).total_seconds(), 1),
    )
    print(f"已更新：{data_path}，站点已重新打包到 {site / 'dist'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
