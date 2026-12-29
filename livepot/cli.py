# -*- coding: utf-8 -*-
"""LivePot 命令行模式入口。"""
import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

from . import asr, config, env, gui, players, positions, quality, router


def cli_main():
    config._print_to_stdout = True
    for attr in ("stdout", "stderr"):
        stream = getattr(sys, attr, None)
        if stream is None:
            setattr(sys, attr, open(os.devnull, "w", encoding="utf-8"))
        else:
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description=f"{config.APP_NAME} — 直播间 / 视频 一键 PotPlayer")
    parser.add_argument("--url", help="直播间或视频链接")
    parser.add_argument("--quality", default="best", help="画质名（默认 best/自动）")
    parser.add_argument("--proxy", action="store_true", help="走代理 127.0.0.1:7890")
    parser.add_argument("--diagnose", action="store_true",
                        help="打印本机硬件/带宽报告并退出")
    parser.add_argument("--doctor", action="store_true",
                        help="一次性体检 PotPlayer/ffmpeg/依赖/Edge/Cookie/ASR/Argos/代理/缓存 状态")
    parser.add_argument("--bench", action="store_true",
                        help="并发测速四大国内平台、斗鱼弹幕 WSS、本地代理与海外线路延迟（毫秒）")
    parser.add_argument("--clean-cache", action="store_true",
                        help="清理 cache\\ 下的缓存视频与字幕文件（保留翻译就绪缓存）")
    parser.add_argument("--part", type=int,
                        help="B站多P视频或番剧选集号（从 1 开始）")
    parser.add_argument("--auto-next", action="store_true",
                        help="B站多P视频或番剧播完当前集后自动连播下一集")
    parser.add_argument("--part-end", type=int,
                        help="配合 --auto-next 指定结束集号（含，默认播至最后一集）")
    parser.add_argument("--out", help="配合 --diagnose，把报告（已脱敏）写到文件")
    parser.add_argument("--check-login", action="store_true",
                        help="验证 B 站 Cookie 登录状态与大会员权限")
    parser.add_argument("--vod-mode", choices=["stream", "cache", "pipe"],
                        help="点播播放方式：stream=本地 DASH/Range 极速秒开（默认，已缓存自动走本地续播，未缓存约 2~3s 起播且可拖）；"
                             "cache=先 8 线程缓存到本地（可拖进度条、跨次续播）；"
                             "pipe=管道兜底（起播快、不能拖）")
    parser.add_argument("--translate", action="store_true",
                        help="开启实时英译中字幕（独立置顶字幕窗）")
    parser.add_argument("--danmaku", action="store_true",
                        help="开启直播弹幕置顶浮窗（支持 B站 / 抖音 / 斗鱼 / 虎牙直播）")
    parser.add_argument("--danmaku-out",
                        help="配合 --danmaku：将直播弹幕同步录制为 PotPlayer 原生滚动 .ass 或 .txt 文件")
    parser.add_argument("--record", nargs="?", const="AUTO", default=None,
                        help="零转码(-c copy)同步录制当前直播到 .ts；不填路径则自动保存到 recordings\\")
    parser.add_argument("--record-mp4", action="store_true",
                        help="配合 --record：录制结束后自动无损封装一份 .mp4")
    parser.add_argument("--srt-out",
                        help="导出双语 .srt 字幕路径（点播可单独导出时间轴对齐 .srt；配合 --translate 时直播边播边录）")
    parser.add_argument("--subtitle-mode", choices=["bilingual", "zh", "en"],
                        help="字幕显示/导出模式：bilingual=双语 / zh=仅中文 / en=仅英文")
    parser.add_argument("--translate-preset", choices=["fast", "balanced", "accurate"],
                        help="翻译质量档位：fast=极速 / balanced=均衡 / accurate=高精度")
    parser.add_argument("--source-lang", choices=["en", "ja", "ko", "auto"],
                        help="实时翻译源语言：en=英语(默认) / ja=日语 / ko=韩语 / auto=自动检测")
    parser.add_argument("--export-favs",
                        help="导出收藏列表到指定 JSON 或 TXT 文件后退出")
    parser.add_argument("--import-favs",
                        help="从 JSON 备份或 TXT 链接清单批量导入收藏（自动归一化与去重）")
    parser.add_argument("--queue-file",
                        help="从文本文件读取多个链接按顺序依次连播（支持跨平台点播/分享文案）")
    parser.add_argument("--stats", action="store_true",
                        help="输出收藏数、最近播放分布与缓存/录制存储占用统计后退出")
    parser.add_argument("--tune-pot", nargs="?", const="status",
                        choices=["status", "balanced", "lowlatency", "quality", "restore"],
                        help="PotPlayer 画质/硬解/低延迟调优：status 体检 / balanced 均衡 / lowlatency 电竞低延迟 / quality 影院高画质 / restore 还原原版")
    parser.add_argument("--split", nargs=2, metavar=("LEFT_URL", "RIGHT_URL"),
                        help="赛事多视角左右分屏同看：同时开启两个 PotPlayer 并自动左右 50%% 对齐")
    parser.add_argument("--check-update", action="store_true",
                        help="检查 GitHub / Gitee 是否有 LivePot 新版本发布")
    parser.add_argument("--sniff", metavar="URL",
                        help="对任意第三方网页执行三层视频流嗅探并输出发现的媒体直链（不拉起播放器）")
    parser.add_argument("--player", choices=["potplayer", "mpv"],
                        help="指定播放器后端：potplayer（默认）或 mpv（支持开源极客硬解后端）")
    parser.add_argument("--seek", metavar="TIME",
                        help="指定起播定位时间点（支持 HH:MM:SS / MM:SS / 秒数，如 03:25 或 205）")
    parser.add_argument("--chapter", type=int,
                        help="点播视频章节直跳编号（从 1 开始，自动解析 B站 / YouTube 章节时间戳）")
    parser.add_argument("--install-ffmpeg", action="store_true",
                        help="一键从官方源自动下载并校验安装 ffmpeg.exe 与 ffprobe.exe 到 tools\\ 目录")
    parser.add_argument("--self-update", action="store_true",
                        help="检查新版本并通过 SHA-256 严格校验执行自动升级（便携版原地替换 / 源码版 git pull）")
    parser.add_argument("--force-new", action="store_true",
                        help="跳过单实例检查，强制启动新 GUI 窗口（调试用）")
    args = parser.parse_args()

    if getattr(args, "vod_mode", None):
        cfg = config._load_config()
        cfg["vod_mode"] = args.vod_mode
        try:
            config.CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
            print(f"点播模式已设为 {args.vod_mode}（写入 config.json）", flush=True)
        except OSError as exc:
            print(f"写 config.json 失败：{exc}", flush=True)

    if getattr(args, "install_ffmpeg", False):
        if config.updater is None:
            print("未加载 updater 模块。", flush=True)
            sys.exit(2)
        px = config.DEFAULT_PROXY if args.proxy else None
        try:
            def _ff_prog(_got, _tot, msg):
                print(f"\r{msg}    ", end="", flush=True)
            res = config.updater.install_ffmpeg_auto(config.TOOLS_DIR, progress_cb=_ff_prog, proxy=px)
            print("", flush=True)
            config.refresh_paths()
            print(f"ffmpeg 自动安装成功：{res['ffmpeg']}（{res['version']}）", flush=True)
        except Exception as exc:
            print(f"\n自动安装 ffmpeg 失败：{exc}", flush=True)
            sys.exit(1)
        if not args.url:
            return

    if getattr(args, "self_update", False):
        if config.updater is None:
            print("未加载 updater 模块。", flush=True)
            sys.exit(2)
        chk = env.check_for_updates(timeout=6.0)
        print(chk["msg"], flush=True)
        if not chk.get("has_update"):
            return
        if not getattr(sys, "frozen", False):
            res = config.updater.git_pull_update(config.BASE)
            print(res["msg"], flush=True)
            sys.exit(0 if res.get("ok") else 1)
        px = config.DEFAULT_PROXY if args.proxy else None
        try:
            rel = config.updater.fetch_latest_release(proxy=px)
            is_lite = (config.asr_engine is None)
            st = config.updater.download_and_stage_update(
                rel,
                config.CACHE_DIR / "_update_stage",
                is_lite=is_lite,
                progress_cb=lambda _g, _t, m: print(f"\r{m}    ", end="", flush=True),
                proxy=px,
            )
            print(f"\nSHA-256 校验通过（{st['sha256'][:16]}…），正在启动延迟替换并重启…", flush=True)
            config.updater.launch_staged_update(st["payload_dir"], config.BASE)
        except Exception as exc:
            print(f"\n自动升级失败：{exc}", flush=True)
            sys.exit(1)
        return

    if getattr(args, "check_login", False):
        r = quality.bili_login_check()
        print(r["msg"], flush=True)
        sys.exit(0 if r.get("ok") else 3)

    if getattr(args, "clean_cache", False):
        r = env.clean_cache(keep_meta=True)
        print(f"缓存清理完成：删除 {r['deleted']} 个文件，释放 {r['freed_mb']:.2f} MB。", flush=True)
        if not args.url and not args.diagnose and not getattr(args, "doctor", False):
            return

    if getattr(args, "export_favs", None):
        r = positions.export_favorites(args.export_favs)
        print(f"已导出 {r['count']} 条收藏到：{r['path']}（格式={r['format']}）", flush=True)
        if not args.url and not getattr(args, "import_favs", None):
            return

    if getattr(args, "import_favs", None):
        r = positions.import_favorites(args.import_favs, merge=True, save=True)
        print(f"导入收藏完成：新增 {r['added']} 条，跳过重复 {r['skipped']} 条，当前共 {r['total']} 条。", flush=True)
        if not args.url and not getattr(args, "split", None) and not getattr(args, "check_update", False):
            return

    if getattr(args, "check_update", False):
        res = env.check_for_updates(timeout=6.0)
        print(res["msg"], flush=True)
        if not args.url and not getattr(args, "split", None) and not getattr(args, "sniff", None):
            return

    if getattr(args, "sniff", None):
        if config.web_sniffer is None:
            print("未加载 web_sniffer 模块。", flush=True)
            sys.exit(2)
        px = config.DEFAULT_PROXY if args.proxy else None
        try:
            sn = config.web_sniffer.sniff(args.sniff, proxy=px)
        except Exception as exc:
            print(f"嗅探失败：{exc}", flush=True)
            sys.exit(1)
        print(f"网页标题：{sn.get('title') or '(无)'}｜方式：{sn.get('source')}｜发现 {len(sn.get('streams') or [])} 条可播流：", flush=True)
        for i, st in enumerate(sn.get("streams") or [], 1):
            print(f"  [{i}] {st.get('label')} -> {config.sanitize(st.get('url', ''))}", flush=True)
        return

    if getattr(args, "split", None):
        u_l, u_r = args.split
        p_l = config.DEFAULT_PROXY if (args.proxy or router.needs_proxy(u_l)) else None
        p_r = config.DEFAULT_PROXY if (args.proxy or router.needs_proxy(u_r)) else None
        res = players.play_split_screen(u_l, u_r, quality_name=args.quality, proxy_left=p_l, proxy_right=p_r)
        config.drain_log()
        print(f"分屏同看已启动：左={res['routes'][0]} ｜ 右={res['routes'][1]}", flush=True)
        return

    if getattr(args, "stats", False):
        st = positions.compute_watch_stats()
        print(st["report"], flush=True)
        if not args.url and not getattr(args, "queue_file", None) and not getattr(args, "tune_pot", None):
            return

    if getattr(args, "tune_pot", None):
        if config.potplayer_tuner is None:
            print("未加载 potplayer_tuner 模块。", flush=True)
            sys.exit(2)
        act = args.tune_pot
        gpu = ((env.probe_env(force=False, with_speed=False).get("hardware") or {}).get("gpu") or "")
        if act == "status":
            info = config.potplayer_tuner.inspect_potplayer(
                pot_exe=config.POTPLAYER, gpu_name=gpu, backup_dir=config.CACHE_DIR
            )
            print(config.potplayer_tuner.format_report(info), flush=True)
        elif act == "restore":
            res = config.potplayer_tuner.restore_backup(
                pot_exe=config.POTPLAYER, backup_dir=config.CACHE_DIR
            )
            print(res["msg"], flush=True)
            if not res.get("ok"):
                sys.exit(2)
        else:
            res = config.potplayer_tuner.apply_preset(
                act, pot_exe=config.POTPLAYER, backup_dir=config.CACHE_DIR
            )
            ucfg = config._ui_cfg()
            ucfg["live_low_latency"] = res["live_low_latency"]
            ucfg["pot_preset"] = act
            try:
                config._save_ui_cfg(ucfg)
            except Exception:
                pass
            print(f"已应用 PotPlayer 调优预设：{res['preset_name']}（改动 {len(res['changes'])} 项）", flush=True)
            for tgt, k, old_v, new_v in res["changes"]:
                print(f"  - [{tgt}] {k}: {old_v} -> {new_v}", flush=True)
            if res.get("potplayer_running"):
                print("提示：检测到 PotPlayer 正在运行，建议重启 PotPlayer 让新渲染/硬解参数生效。", flush=True)
            info_after = config.potplayer_tuner.inspect_potplayer(
                pot_exe=config.POTPLAYER, gpu_name=gpu, backup_dir=config.CACHE_DIR
            )
            print(f"调优后评分：{info_after['score']} / 100", flush=True)
        if not args.url and not getattr(args, "split", None) and not getattr(args, "check_update", False):
            return

    if getattr(args, "queue_file", None):
        q_urls = positions.load_queue_urls(args.queue_file)
        if not q_urls:
            print(f"队列文件中未解析到有效链接：{args.queue_file}", flush=True)
            sys.exit(1)
        config.log(f"开始跨平台队列连播（共 {len(q_urls)} 条）…")
        try:
            for idx_q, q_url in enumerate(q_urls, 1):
                q_proxy = config.DEFAULT_PROXY if (args.proxy or router.needs_proxy(q_url)) else None
                config.log(f"[队列 {idx_q}/{len(q_urls)}] 播放：{q_url}")
                try:
                    route = players.play(q_url, args.quality, q_proxy)
                    config.log(f"[队列 {idx_q}/{len(q_urls)}] 已用路线：{route}")
                except Exception as exc:
                    config.log(f"[队列 {idx_q}/{len(q_urls)}] 跳过失败链接：{exc}")
                    continue
                while not config._play_done.is_set():
                    time.sleep(0.5)
        except KeyboardInterrupt:
            config.log("用户中断队列连播，退出。")
        return

    if getattr(args, "doctor", False):
        doc = env.run_doctor()
        print(doc["report"], flush=True)
        if args.out:
            try:
                Path(args.out).expanduser().write_text(doc["report"], encoding="utf-8")
                print(f"\n体检报告已写入：{args.out}", flush=True)
            except OSError as exc:
                print(f"写体检报告失败：{exc}", flush=True)
        return

    if getattr(args, "bench", False):
        b = env.run_bench()
        print(b["report"], flush=True)
        if args.out:
            try:
                Path(args.out).expanduser().write_text(b["report"], encoding="utf-8")
                print(f"\n测速报告已写入：{args.out}", flush=True)
            except OSError as exc:
                print(f"写测速报告失败：{exc}", flush=True)
        return

    if args.diagnose:
        env_data = env.probe_env(force=True)
        s = env.env_summary(env_data)
        report = env.build_diagnostic_report(env_data, s)
        print(report, flush=True)
        if args.out:
            try:
                Path(args.out).expanduser().write_text(report, encoding="utf-8")
                print(f"\n报告已写入：{args.out}", flush=True)
            except OSError as exc:
                print(f"写报告失败：{exc}", flush=True)
        return

    if not args.url:
        print("未提供 --url，打开图形窗口…", flush=True)
        config._print_to_stdout = False
        gui.run_gui(force_new=bool(getattr(args, "force_new", False)))
        return

    proxy = config.DEFAULT_PROXY if args.proxy else None
    auto_next_queue = []
    norm_entry = router.normalize_url(args.url)
    if router.detect_platform(norm_entry) == "bilibili" and (
        getattr(args, "part", None) or getattr(args, "auto_next", False)
    ):
        p_url, p_lbl, p_all = quality.resolve_bili_part_url(norm_entry, getattr(args, "part", None) or 1)
        if p_all:
            if getattr(args, "auto_next", False) and len(p_all) > 1:
                auto_next_queue = quality.compute_part_sequence(
                    p_all,
                    start_part=getattr(args, "part", None) or 1,
                    end_part=getattr(args, "part_end", None),
                )
                if auto_next_queue:
                    args.url = auto_next_queue[0]["url"]
                    config.log(
                        f"B站连播队列（共 {len(auto_next_queue)}/{len(p_all)} 集）："
                        f"{auto_next_queue[0]['label']} → {auto_next_queue[-1]['label']}"
                    )
            elif p_lbl:
                config.log(f"B站选集（共 {len(p_all)} 集）：选中 {p_lbl}")
                args.url = p_url

    # 纯离线点播导出双语 .srt 模式（传了 --srt-out 且未同时传 --translate）
    if getattr(args, "srt_out", None) and not getattr(args, "translate", False):
        tcfg = config._translate_cfg()
        if getattr(args, "subtitle_mode", None):
            tcfg["display_mode"] = args.subtitle_mode
        if getattr(args, "translate_preset", None):
            tcfg["quality_preset"] = args.translate_preset
        if getattr(args, "source_lang", None):
            tcfg["source_lang"] = args.source_lang
        try:
            res = asr.export_srt_for_url(
                args.url,
                quality_name=args.quality,
                srt_out=args.srt_out,
                proxy=proxy,
                tcfg=tcfg,
                mode=tcfg.get("display_mode", "bilingual"),
            )
            config.log(f"双语字幕导出完成：{res['srt_path']}（{res['count']} 条，时长 {res['duration_sec']:.1f}s，"
                       f"ASR {res['asr_sec']:.2f}s + 翻译 {res['trans_sec']:.2f}s，后端={res['backend']}，设备={res['device']}）")
            return
        except Exception as exc:
            config.log(f"导出字幕失败：{exc}")
            sys.exit(1)

    platform = router.detect_platform(args.url)
    seek_sec = players.parse_seek_seconds(getattr(args, "seek", None))
    if getattr(args, "chapter", None) and args.chapter >= 1 and seek_sec <= 0:
        try:
            _items, _cmeta = quality.list_qualities_with_timeout(args.url, proxy, timeout=30.0)
            chs = _cmeta.get("chapters") or []
            if 1 <= args.chapter <= len(chs):
                chosen_ch = chs[args.chapter - 1]
                seek_sec = float(chosen_ch["start_time"])
                config.log(f"章节直跳：{chosen_ch['label']}（{seek_sec:.0f}s）")
            else:
                config.log(f"提示：视频仅检测到 {len(chs)} 个章节，忽略 --chapter {args.chapter}。")
        except Exception as exc:
            config.log(f"解析视频章节失败（继续正常播放）：{exc}")

    chosen_backend = getattr(args, "player", None) or config.player_backend()
    config.log(f"命令行播放：平台={router.platform_name(platform)}，画质={args.quality}，"
               f"播放器={chosen_backend}，代理={'开' if proxy else '关'}"
               + (f"，定位={quality.format_seek_hms(seek_sec)}" if seek_sec > 0.5 else ""))
    if router.needs_proxy(args.url) and not args.proxy:
        config.log("提示：该平台为海外平台，建议加 --proxy 走代理。")

    try:
        route = players.play(args.url, args.quality, proxy, seek_sec=seek_sec, backend=chosen_backend)
        config.log(f"已用路线：{route}。播放结束后进程自动退出。")
    except config.huya.OfflineError as exc:
        config.log(f"未开播：{exc}")
        sys.exit(2)
    except Exception as exc:
        config.log(f"播放失败：{exc}")
        sys.exit(1)

    # 播放由后台线程/子进程承载；命令行阻塞直到播放结束（用户关闭播放器），Ctrl+C 可中断。
    rec_cli_box = {"rec": None, "stop": threading.Event()}
    if getattr(args, "record", None):
        def _boot_cli_rec():
            try:
                r = asr.start_live_recording(
                    out_path=args.record,
                    label=platform,
                    stop_flag=rec_cli_box["stop"],
                    on_status=lambda s: None,
                    auto_remux_mp4=bool(getattr(args, "record_mp4", False)),
                )
                if rec_cli_box["stop"].is_set() and r is not None:
                    r.stop()
                else:
                    rec_cli_box["rec"] = r
            except Exception as exc:
                config.log(f"启动直播录制失败（播放照常进行）：{exc}")

        threading.Thread(target=_boot_cli_rec, daemon=True).start()

    def _cli_stop_rec():
        rec_cli_box["stop"].set()
        r = rec_cli_box.get("rec")
        rec_cli_box["rec"] = None
        if r is not None:
            try:
                st = r.stop(timeout=5.0)
                config.log(f"录制已停止：{st.get('out_path')}（{st.get('mb', 0):.2f} MB，耗时 {st.get('elapsed_sec', 0):.1f}s）"
                           + (f"，已无损封装 {st.get('remuxed_mp4')}" if st.get("remuxed_mp4") else ""))
            except Exception:
                pass

    dm_cli_ctrl = None
    if getattr(args, "danmaku", False):
        if config.danmaku_mod is None:
            config.log("未加载 danmaku 模块，跳过弹幕。")
        elif not getattr(args, "translate", False):
            # 仅开启弹幕模式：主线程承载 DanmakuOverlay 独立右侧弹幕窗
            dm_holder = {"ctrl": None, "stop": threading.Event()}

            dm_rec = None
            dm_out_path = getattr(args, "danmaku_out", None)
            if dm_out_path and hasattr(config.danmaku_mod, "DanmakuRecorder"):
                try:
                    dm_rec = config.danmaku_mod.DanmakuRecorder(dm_out_path)
                    config.log(f"弹幕同步录制已开启：{dm_out_path}")
                except Exception as exc:
                    config.log(f"无法创建弹幕录制文件 {dm_out_path}：{exc}")

            def _cli_stop_dm():
                dm_holder["stop"].set()
                c = dm_holder.get("ctrl")
                dm_holder["ctrl"] = None
                if c is not None:
                    try:
                        c.stop()
                    except Exception:
                        pass
                if dm_rec is not None:
                    try:
                        dm_rec.close()
                    except Exception:
                        pass

            dcfg = config._danmaku_cfg()
            dm_flt = config.danmaku_mod.DanmakuFilter(
                blocked_keywords=dcfg.get("blocked_keywords", []),
                dedupe_window_sec=dcfg.get("dedupe_window_sec", 3.0),
                max_same_text=dcfg.get("max_same_text", 2),
                enabled=bool(dcfg.get("filter_enabled", True)),
            )

            def _cli_save_dm_state(st):
                try:
                    cur = config._danmaku_cfg()
                    cur.update(st)
                    config._save_danmaku_cfg(cur)
                except Exception:
                    pass

            dm_win = config.danmaku_mod.DanmakuOverlay(
                parent=None,
                font_size=dcfg.get("font_size", 13),
                opacity=dcfg.get("opacity", 0.78),
                width=dcfg.get("win_w", 360),
                height=dcfg.get("win_h", 440),
                x=dcfg.get("win_x"),
                y=dcfg.get("win_y"),
                on_close=_cli_stop_dm,
                on_state_change=_cli_save_dm_state,
                dm_filter=dm_flt,
            )

            def _on_dm(user, text, _meta):
                if dm_win.push(user, text) and dm_rec is not None:
                    dm_rec.add(user, text)
                config.log(f"[弹幕] {user}: {text}")

            dm_holder["ctrl"] = config.danmaku_mod.start_danmaku(
                router.normalize_url(args.url),
                on_danmaku=_on_dm,
                on_status=dm_win.set_status,
                log_fn=config.log,
            )

            def _poll_dm_done():
                if config._play_done.is_set() or dm_holder["stop"].is_set():
                    _cli_stop_dm()
                    dm_win.close()
                    return
                dm_win.win.after(300, _poll_dm_done)

            dm_win.win.after(300, _poll_dm_done)
            try:
                dm_win.mainloop()
            except KeyboardInterrupt:
                config.log("用户中断，退出。")
            finally:
                _cli_stop_dm()
                dm_win.close()
            try:
                while not config._play_done.is_set():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                config.log("用户中断，退出。")
            return
        else:
            # 同时开了 --translate 与 --danmaku：弹幕在 CLI 实时输出日志，字幕窗由下方主循环承载
            dm_cli_ctrl = config.danmaku_mod.start_danmaku(
                router.normalize_url(args.url),
                on_danmaku=lambda u, t, _m: config.log(f"[弹幕] {u}: {t}"),
                on_status=lambda s: config.log(f"[弹幕状态] {s}"),
                log_fn=config.log,
            )

    if getattr(args, "translate", False):
        if config.asr_engine is None:
            config.log("未安装 faster-whisper，请执行：pip install faster-whisper（播放照常进行）")
        else:
            tcfg = config._translate_cfg()
            if getattr(args, "subtitle_mode", None):
                tcfg["display_mode"] = args.subtitle_mode
            if getattr(args, "translate_preset", None):
                tcfg["quality_preset"] = args.translate_preset
            if getattr(args, "source_lang", None):
                tcfg["source_lang"] = args.source_lang
            cap_state = {"ctrl": None, "stop": threading.Event()}

            def _cli_stop_caption():
                cap_state["stop"].set()
                ctrl = cap_state.get("ctrl")
                cap_state["ctrl"] = None
                if ctrl is not None:
                    try:
                        ctrl.stop()
                    except Exception:
                        pass

            def _cli_save_win_state(st):
                try:
                    cur = config._translate_cfg()
                    cur.update(st)
                    config._save_translate_cfg(cur)
                except Exception:
                    pass

            if config.caption_window is not None:
                win = config.caption_window.CaptionWindow(
                    parent=None,
                    font_size=tcfg.get("font_size", 28),
                    opacity=tcfg.get("opacity", 0.85),
                    on_close=_cli_stop_caption,
                    display_mode=tcfg.get("display_mode", "bilingual"),
                    x=tcfg.get("win_x"),
                    y=tcfg.get("win_y"),
                    width=tcfg.get("win_w"),
                    on_state_change=_cli_save_win_state,
                )

                def _on_cap(en, zh, meta):
                    win.show(en, zh)
                    config.log(f"[字幕#{meta['index']}] EN: {en}"
                               + (f" | ZH: {zh}" if zh else "")
                               + f" (ASR {meta['asr_ms']:.0f}ms, 翻译 {meta['trans_ms']:.0f}ms, 总 {meta['total_ms']:.0f}ms)")

                def _boot():
                    ctrl = asr.start_live_caption(
                        on_caption=_on_cap,
                        on_status=win.set_status,
                        tcfg=tcfg,
                        stop_flag=cap_state["stop"],
                        srt_out=getattr(args, "srt_out", None),
                        subtitle_mode=tcfg.get("display_mode", "bilingual"),
                    )
                    if cap_state["stop"].is_set() and ctrl is not None:
                        ctrl.stop()
                    else:
                        cap_state["ctrl"] = ctrl

                threading.Thread(target=_boot, daemon=True).start()

                def _poll_done():
                    if config._play_done.is_set() or cap_state["stop"].is_set():
                        _cli_stop_caption()
                        win.close()
                        return
                    win.win.after(300, _poll_done)

                win.win.after(300, _poll_done)
                try:
                    win.mainloop()
                except KeyboardInterrupt:
                    config.log("用户中断，退出。")
                finally:
                    _cli_stop_caption()
                    if dm_cli_ctrl is not None:
                        try:
                            dm_cli_ctrl.stop()
                        except Exception:
                            pass
                    win.close()
                # 若字幕窗先被关掉，继续等到主播放结束
                try:
                    while not config._play_done.is_set():
                        time.sleep(0.5)
                except KeyboardInterrupt:
                    config.log("用户中断，退出。")
                return
            else:
                def _on_cap_cli(en, zh, meta):
                    config.log(f"[字幕#{meta['index']}] EN: {en}" + (f" | ZH: {zh}" if zh else ""))

                ctrl = asr.start_live_caption(
                    on_caption=_on_cap_cli,
                    tcfg=tcfg,
                    stop_flag=cap_state["stop"],
                    srt_out=getattr(args, "srt_out", None),
                    subtitle_mode=tcfg.get("display_mode", "bilingual"),
                )
                cap_state["ctrl"] = ctrl
                try:
                    while not config._play_done.is_set():
                        time.sleep(0.5)
                except KeyboardInterrupt:
                    config.log("用户中断，退出。")
                finally:
                    _cli_stop_caption()
                return

    try:
        while not config._play_done.is_set():
            time.sleep(0.5)
        _cli_stop_rec()
        # B 站多 P / 番剧自动连播：顺序播放剩余集数（Ctrl+C 随时中断）
        if len(auto_next_queue) > 1:
            for nxt in auto_next_queue[1:]:
                nxt_url = nxt.get("url") or ""
                nxt_lbl = nxt.get("label") or nxt_url
                if not nxt_url:
                    continue
                config.log(f"自动连播下一集：{nxt_lbl}")
                try:
                    route = players.play(nxt_url, args.quality, proxy)
                    config.log(f"已用路线：{route}（{nxt_lbl}）。")
                except Exception as exc:
                    config.log(f"连播下一集失败（{nxt_lbl}）：{exc}")
                    break
                while not config._play_done.is_set():
                    time.sleep(0.5)
    except KeyboardInterrupt:
        config.log("用户中断，退出。")
    finally:
        _cli_stop_rec()
