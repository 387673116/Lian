#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定时校验并更新 tv/jingqu.m3u：剔除失效的直播源，必要时切换 whatsupcams CDN。"""

from __future__ import annotations

import concurrent.futures
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
M3U_PATH = ROOT / "tv" / "jingqu.m3u"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TIMEOUT = 12
WORKERS = 24
MAX_READ = 64 * 1024
SSL_CTX = ssl.create_default_context()
WHATSUP_RE = re.compile(r"^https://cdn-(\d{3})\.whatsupcams\.com(/.*)$")
DOMESTIC_GROUPS = {"直播中国", "中国"}


def country_group(entry: "Entry") -> str:
    """输出时按国家分组：国内统一归「中国」，国外取名称「国家·地名」中的国家前缀。"""
    if entry.group in DOMESTIC_GROUPS:
        return "中国"
    if entry.group in ("世界慢直播", "世界景区"):
        if "·" in entry.name:
            country = entry.name.split("·", 1)[0].strip()
            if country and country not in DOMESTIC_GROUPS:
                return country
        return entry.group
    return entry.group


def display_name(entry: "Entry") -> str:
    """同一国家分类内去掉重复的国家前缀；「中国」保留省份，「世界景区」保留国家名。"""
    if entry.group in ("中国", "直播中国", "世界景区", "世界慢直播"):
        return entry.name
    prefix = entry.group + "·"
    if entry.name.startswith(prefix):
        rest = entry.name[len(prefix):].strip()
        if rest:
            return rest
    return entry.name


@dataclass
class Entry:
    name: str
    group: str
    url: str
    original_url: str = ""
    status: str = ""


def clean_attr(value: str) -> str:
    return (value or "").replace("\\", "\\\\").replace('"', '\\"').strip()


def parse_m3u(text: str) -> list[Entry]:
    entries: list[Entry] = []
    pending: tuple[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            group_m = re.search(r'group-title="([^"]*)"', line)
            tvg_m = re.search(r'tvg-name="([^"]*)"', line)
            tail_m = re.search(r'group-title="[^"]*",(.*)$', line)
            if not tail_m:
                tail_m = re.search(r",(.*)$", line)
            name = (tail_m.group(1) if tail_m else "").strip()
            if not name and tvg_m:
                name = tvg_m.group(1).strip()
            if not name:
                continue
            group = (group_m.group(1).strip() if group_m else "其他")
            tvg_name = (tvg_m.group(1).strip() if tvg_m else name)
            pending = (name, group if tvg_name == name else group)
            # 保留 tvg-name 与显示名一致即可；原文件里两者本来相同。
        elif line.startswith("http://") or line.startswith("https://"):
            if not pending:
                continue
            name, group = pending
            entries.append(Entry(name=name, group=group, url=line, original_url=line))
            pending = None
    return entries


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

    if "#EXTM3U" not in body:
        return False, "不是 m3u8"
    if "#EXTINF" not in body:
        return False, "空列表"
    if "#EXT-X-ENDLIST" in body:
        return False, "已结束 ENDLIST"
    return True, "ok"


def candidate_urls(url: str, group: str) -> list[str]:
    if group != "世界慢直播":
        return [url]
    match = WHATSUP_RE.match(url)
    if not match:
        return [url]
    current = int(match.group(1))
    path = match.group(2)
    result = [url]
    for offset in (1, 2):
        n = ((current - 1 + offset) % 8) + 1
        alt = f"https://cdn-{n:03d}.whatsupcams.com{path}"
        if alt not in result:
            result.append(alt)
    return result


def check_entry(entry: Entry) -> Entry:
    candidates = candidate_urls(entry.url, entry.group)
    last_reason = "unknown"
    for idx, url in enumerate(candidates):
        attempts = 2 if idx == 0 else 1
        for attempt in range(attempts):
            ok, reason = fetch_m3u8(url)
            if ok:
                entry.url = url
                entry.status = "ok" if url == entry.original_url else "host_updated"
                return entry
            last_reason = reason
            if attempt == 0 and idx == 0:
                time.sleep(0.4)
    entry.status = f"invalid:{last_reason}"
    return entry


def build_m3u(entries: list[Entry]) -> str:
    lines = ["#EXTM3U"]
    seen_urls: set[str] = set()
    for entry in entries:
        if entry.url in seen_urls:
            continue
        seen_urls.add(entry.url)
        name = display_name(entry)
        tvg = clean_attr(name)
        group = clean_attr(entry.group)
        lines.append(f'#EXTINF:-1 tvg-name="{tvg}" group-title="{group}",{name}')
        lines.append(entry.url)
    return "\n".join(lines) + "\n"


def write_summary(total: int, valid: int, updated: int, removed: list[Entry], by_group: dict, before_group: dict) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [
        "## jingqu.m3u 更新结果",
        "",
        f"- 校验前：**{total}** 路",
        f"- 校验后：**{valid}** 路",
        f"- 切换 CDN：**{updated}** 路",
        f"- 剔除失效：**{len(removed)}** 路",
        "",
        "### 校验后分组",
        "",
        "| 国家/分组 | 路数 |",
        "|---|---:|",
    ]
    for group in sorted(by_group):
        lines.append(f"| {group} | {by_group[group]} |")
    if removed:
        lines += ["", "### 被剔除的频道", ""]
        for e in removed:
            lines.append(f"- {e.name} — {e.status}")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception:
        pass


def main() -> int:
    if not M3U_PATH.exists():
        print(f"错误：找不到 {M3U_PATH}", file=sys.stderr)
        return 1
    original_text = M3U_PATH.read_text(encoding="utf-8")
    entries = parse_m3u(original_text)
    if not entries:
        print("错误：jingqu.m3u 中没有解析到任何条目", file=sys.stderr)
        return 1

    before_group = Counter(e.group for e in entries)
    print(f"开始校验 {len(entries)} 路：{dict(before_group)}", flush=True)
    checked: list[Entry] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(check_entry, e) for e in entries]
        for done, fut in enumerate(concurrent.futures.as_completed(futures), 1):
            checked.append(fut.result())
            if done % 50 == 0 or done == len(entries):
                ok_n = sum(1 for e in checked if e.status in ("ok", "host_updated"))
                print(f"进度 {done}/{len(entries)}，当前有效 {ok_n}", flush=True)

    # 保持原始顺序
    order = {id(e): i for i, e in enumerate(entries)}
    checked.sort(key=lambda e: order[id(e)])

    valid_entries = [e for e in checked if e.status in ("ok", "host_updated")]
    removed = [e for e in checked if e.status not in ("ok", "host_updated")]
    updated = [e for e in checked if e.status == "host_updated"]
    valid_orig_group = Counter(e.group for e in valid_entries)

    total = len(entries)
    if len(valid_entries) < total * 0.5:
        print(f"安全中止：有效数 {len(valid_entries)}/{total} 低于 50%，可能是网络异常，不覆盖文件", file=sys.stderr)
        write_summary(total, len(valid_entries), len(updated), removed, valid_orig_group, before_group)
        return 2
    domestic_total = sum(c for g, c in before_group.items() if g in DOMESTIC_GROUPS)
    domestic_valid = sum(c for g, c in valid_orig_group.items() if g in DOMESTIC_GROUPS)
    if domestic_total > 0 and domestic_valid == 0:
        print(f"安全中止：国内分组全部失效（{domestic_total} 路），不覆盖文件", file=sys.stderr)
        write_summary(total, len(valid_entries), len(updated), removed, valid_orig_group, before_group)
        return 2
    foreign_total = total - domestic_total
    foreign_valid = len(valid_entries) - domestic_valid
    if foreign_total > 0 and foreign_valid < foreign_total * 0.5:
        print("安全中止：国外分组有效数低于 50%，不覆盖文件", file=sys.stderr)
        write_summary(total, len(valid_entries), len(updated), removed, valid_orig_group, before_group)
        return 2

    # 输出统一按国家分组；少于 6 条的国家合并到「世界景区」
    for e in valid_entries:
        e.group = country_group(e)
    country_counts = Counter(e.group for e in valid_entries)
    for e in valid_entries:
        if e.group != "中国" and country_counts[e.group] < 6:
            e.group = "世界景区"
    by_group = Counter(e.group for e in valid_entries)

    new_text = build_m3u(valid_entries)
    changed = new_text != original_text
    if changed:
        M3U_PATH.write_text(new_text, encoding="utf-8", newline="\n")
        print(f"已写入 {M3U_PATH}：{total} -> {len(valid_entries)} 路，切换 CDN {len(updated)} 路，剔除 {len(removed)} 路")
    else:
        print(f"无变化：{len(valid_entries)} 路全部有效")
    if removed:
        for e in removed:
            print(f"剔除：{e.name} | {e.original_url} | {e.status}")

    write_summary(total, len(valid_entries), len(updated), removed, by_group, before_group)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())