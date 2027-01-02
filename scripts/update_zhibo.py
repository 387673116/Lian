#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定时采集 TVBox live.txt 的央视/卫视/少儿频道，按频道合并线路并探活，输出 tv/zhibo.m3u。"""
from __future__ import annotations

import concurrent.futures
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "tv" / "zhibo.m3u"
SOURCE_URLS = [
    "https://raw.githubusercontent.com/yoursmile66/TVBox/main/live.txt",
    "https://gh.999986.xyz/raw.githubusercontent.com/yoursmile66/TVBox/main/live.txt",
]
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TIMEOUT = 8
WORKERS = 32
MAX_READ = 64 * 1024
SSL_CTX = ssl.create_default_context()
TARGET_SECTIONS = ("央视", "卫视", "少儿频道")
GROUP_NAME = {"央视": "央视", "卫视": "卫视", "少儿频道": "少儿"}
CCTV_ORDER = [
    "CCTV1", "CCTV2", "CCTV3", "CCTV4", "CCTV5", "CCTV5+",
    "CCTV6", "CCTV7", "CCTV8", "CCTV9", "CCTV10", "CCTV11",
    "CCTV12", "CCTV13", "CCTV14", "CCTV15", "CCTV16", "CCTV17",
]
EXCLUDED_WEISHI = {"人间卫视"}


@dataclass
class Channel:
    name: str
    group: str
    urls: list[str] = field(default_factory=list)
    valid_urls: list[str] = field(default_factory=list)


def fetch_text(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=25, context=SSL_CTX) as resp:
        status = getattr(resp, "status", 200)
        if status not in (200, 206):
            raise RuntimeError(f"HTTP {status}")
        return resp.read().decode("utf-8", errors="ignore")


def fetch_source() -> str:
    last_err = None
    for url in SOURCE_URLS:
        try:
            text = fetch_text(url)
            if "#genre#" in text:
                return text
            last_err = RuntimeError("源内容没有 #genre# 分区")
        except Exception as exc:
            last_err = exc
            print(f"拉取失败：{url} -> {exc}", file=sys.stderr)
    raise RuntimeError(f"无法获取 live.txt：{last_err}")


def normalize_cctv(name: str) -> str | None:
    n = name.replace(" ", "").replace("　", "").replace("－", "-").replace("—", "-").upper()
    m = re.match(r"^CCTV-?(\d{1,2})(\+)?$", n)
    if not m:
        return None
    num = int(m.group(1))
    plus = bool(m.group(2))
    if num < 1 or num > 17:
        return None
    if plus and num != 5:
        return None
    return f"CCTV{num}{'+' if plus else ''}"


def normalize_weishi(name: str) -> str | None:
    n = name.replace(" ", "").replace("　", "").strip()
    if not n.endswith("卫视"):
        return None
    if "4K" in n.upper() or n in EXCLUDED_WEISHI:
        return None
    return n


def normalize_kids(name: str) -> str | None:
    n = name.replace(" ", "").replace("　", "").strip()
    if "少儿" in n or "卡通" in n:
        return n
    return None


def clean_url(raw: str) -> str | None:
    url = raw.strip()
    if ";" in url:
        url = url.split(";", 1)[0].strip()
    url = url.rstrip("#").strip()
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return None


def parse_channels(text: str) -> tuple[OrderedDict[str, Channel], Counter]:
    section = ""
    channels: OrderedDict[str, Channel] = OrderedDict()
    raw_counts = Counter()
    for line in text.splitlines():
        s = line.strip().lstrip("\ufeff")
        if not s:
            continue
        if "#genre#" in s:
            section = s.split(",", 1)[0].replace("#genre#", "").strip()
            continue
        if section not in TARGET_SECTIONS:
            continue
        if "," not in s:
            continue
        name, rest = s.split(",", 1)
        name = name.strip()
        url = clean_url(rest)
        if not url:
            continue
        if section == "央视":
            canonical = normalize_cctv(name)
            group = "央视"
        elif section == "卫视":
            canonical = normalize_weishi(name)
            group = "卫视"
        else:
            canonical = normalize_kids(name)
            group = "少儿"
        if not canonical:
            continue
        raw_counts[group] += 1
        ch = channels.get(canonical)
        if ch is None:
            ch = Channel(name=canonical, group=group)
            channels[canonical] = ch
        if url not in ch.urls:
            ch.urls.append(url)
    return channels, raw_counts


def fetch_m3u8(url: str) -> tuple[bool, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/vnd.apple.mpegurl, application/x-mpegURL, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=SSL_CTX) as resp:
            status = getattr(resp, "status", 200)
            if status not in (200, 206):
                return False, f"HTTP {status}"
            body = resp.read(MAX_READ).decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except Exception as exc:  # timeout / DNS / TLS / reset
        return False, type(exc).__name__
    if "#EXTM3U" not in body and "#EXTINF" not in body:
        return False, "不是 m3u8"
    if "#EXT-X-ENDLIST" in body:
        return False, "已结束 ENDLIST"
    return True, "ok"


def check_url(url: str) -> tuple[str, bool, str]:
    for attempt in range(2):
        ok, reason = fetch_m3u8(url)
        if ok:
            return url, True, reason
        if attempt == 0:
            time.sleep(0.3)
        else:
            return url, False, reason
    return url, False, "unknown"


def build_m3u(channels: list[Channel]) -> str:
    lines = ["#EXTM3U"]
    for ch in channels:
        name = ch.name.replace('"', '\\"')
        lines.append(f'#EXTINF:-1 tvg-name="{name}" group-title="{ch.group}",{ch.name}')
        lines.extend(ch.valid_urls)
    return "\n".join(lines) + "\n"


def write_summary(
    fetched: int,
    total_urls: int,
    valid_urls: int,
    channels_before: list[Channel],
    channels_after: list[Channel],
    removed_channels: list[Channel],
) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [
        "## tv/zhibo.m3u 更新结果",
        "",
        f"- 采集分区线路（过滤前）：**{fetched}** 路",
        f"- 频道合并去重后线路：**{total_urls}** 路，**{len(channels_before)}** 个频道",
        f"- 探活通过线路：**{valid_urls}** 路",
        f"- 输出频道：**{len(channels_after)}** 个",
        "",
        "| 分组 | 频道数 | 线路数 |",
        "|---|---:|---:|",
    ]
    for g in ("央视", "卫视", "少儿"):
        chs = [c for c in channels_after if c.group == g]
        lines.append(f"| {g} | {len(chs)} | {sum(len(c.valid_urls) for c in chs)} |")
    if removed_channels:
        lines += ["", "### 全部线路失效被剔除的频道", ""]
        for c in removed_channels:
            lines.append(f"- {c.name}（{c.group}，{len(c.urls)} 路）")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception:
        pass


def main() -> int:
    try:
        text = fetch_source()
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    channels_map, raw_counts = parse_channels(text)
    channels_before = list(channels_map.values())
    if not channels_before:
        print("错误：没有从 live.txt 解析到央视/卫视/少儿频道", file=sys.stderr)
        return 1

    # 按固定顺序排序：央视按 CCTV1..CCTV17，其余保持原始出现顺序
    cctv = sorted(
        [c for c in channels_before if c.group == "央视"],
        key=lambda c: CCTV_ORDER.index(c.name) if c.name in CCTV_ORDER else 99,
    )
    weishi = [c for c in channels_before if c.group == "卫视"]
    kids = [c for c in channels_before if c.group == "少儿"]
    channels_before = cctv + weishi + kids

    all_urls: list[str] = []
    url_owner: dict[str, list[Channel]] = {}
    for ch in channels_before:
        for u in ch.urls:
            if u not in url_owner:
                url_owner[u] = []
                all_urls.append(u)
            url_owner[u].append(ch)

    print(
        f"采集完成：央视 {len(cctv)} 个频道/{sum(len(c.urls) for c in cctv)} 路，"
        f"卫视 {len(weishi)} 个/{sum(len(c.urls) for c in weishi)} 路，"
        f"少儿 {len(kids)} 个/{sum(len(c.urls) for c in kids)} 路；"
        f"去重后待检测 {len(all_urls)} 路",
        flush=True,
    )
    if not all_urls:
        print("错误：没有可检测的线路", file=sys.stderr)
        return 1

    results: dict[str, tuple[bool, str]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(check_url, u) for u in all_urls]
        for done, fut in enumerate(concurrent.futures.as_completed(futures), 1):
            u, ok, reason = fut.result()
            results[u] = (ok, reason)
            if done % 40 == 0 or done == len(all_urls):
                ok_n = sum(1 for v in results.values() if v[0])
                print(f"检测进度 {done}/{len(all_urls)}，通过 {ok_n}", flush=True)

    valid_urls_total = 0
    channels_after: list[Channel] = []
    removed_channels: list[Channel] = []
    for ch in channels_before:
        ch.valid_urls = [u for u in ch.urls if results.get(u, (False, ""))[0]]
        valid_urls_total += len(ch.valid_urls)
        if ch.valid_urls:
            channels_after.append(ch)
        else:
            removed_channels.append(ch)
            print(f"剔除频道（全部线路失效）：{ch.name} | " + ", ".join(f"{u}={results.get(u,(False,''))[1]}" for u in ch.urls))

    # 安全阀：探活通过过少时，不覆盖旧文件，避免网络异常把列表清空
    if valid_urls_total == 0 or len(channels_after) < 5 or valid_urls_total < max(5, len(all_urls) * 0.08):
        print(
            f"安全中止：有效线路 {valid_urls_total}/{len(all_urls)}，有效频道 {len(channels_after)}/{len(channels_before)}，不覆盖 {OUT_PATH}",
            file=sys.stderr,
        )
        write_summary(raw_counts.total(), len(all_urls), valid_urls_total, channels_before, channels_after, removed_channels)
        return 2

    new_text = build_m3u(channels_after)
    old_text = OUT_PATH.read_text(encoding="utf-8") if OUT_PATH.exists() else ""
    if new_text != old_text:
        OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUT_PATH.write_text(new_text, encoding="utf-8", newline="\n")
        print(f"已写入 {OUT_PATH}：{len(channels_before)} -> {len(channels_after)} 个频道，{len(all_urls)} -> {valid_urls_total} 路")
    else:
        print(f"无变化：{len(channels_after)} 个频道，{valid_urls_total} 路全部有效")

    write_summary(raw_counts.total(), len(all_urls), valid_urls_total, channels_before, channels_after, removed_channels)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
