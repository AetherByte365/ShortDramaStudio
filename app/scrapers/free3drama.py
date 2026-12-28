# -*- coding: utf-8 -*-
"""Free3Drama 适配器（可配置域名，最佳努力）。

说明：截至 2026-12，公开网络无法确认 free3drama 的稳定官网域名与页面结构
（www.free3drama.com 无法解析/访问）。因此这里用通用 HTML 规则 + 可配置入口：
在控制台「定时与平台 → Free3Drama」把 base_url / entry_urls 改成实际可访问的域名即可。
"""
from __future__ import annotations

from .generic import GenericHtmlAdapter


class Free3DramaAdapter(GenericHtmlAdapter):
    name = "free3drama"
    display_name = "Free3Drama"
    default_country = "美国"
    base_url = "https://www.free3drama.com"
    verified = False
    notes = "官网域名未能从公开网络确认（默认 free3drama.com，可能需替换）。使用通用 HTML 规则解析，可在平台设置里覆盖 base_url 与 entry_urls。"
    download_level = "unverified"
    download_badge = "域名不存在·爬取不了"
    can_download_full = False
    download_notice = (
        "【当前爬取不了】实测（2026-12-23）默认域名 www.free3drama.com 无法解析（DNS getaddrinfo failed，域名不存在/未开通），"
        "入口页与抓取均失败（0 部剧）。该项目只是通用解析模板，官网域名从未确认。请到「定时与平台 → Free3Drama → 配置」填入真实可访问的域名后再用；"
        "若没有有效域名，建议关闭该平台开关，避免每次定时任务空跑。"
    )
    download_test_note = "2026-12-23 实测：DNS 解析失败，入口页返回 502/连接失败，未抓到任何剧集，未进行下载。"
    entry_urls = ["/", "/new", "/latest", "/trending", "/browse"]
    detail_re = r"/(?:drama|episode|episodes|movie|playlet|show|detail|video|series|watch|short)s?/[^/?#]+"
    detail_exclude_re = r"(?:-ep-|[-/]ep[-_]?\d+|episode[-_]?\d+)"
    id_re = r"(\d{4,}|[0-9a-f]{24})"
    episode_re = r"(?:-ep-|episode[-_]?|/ep[-_]?)(\d+)(?:$|[?#/&])"
    tag_re = r"/(?:genres?|tags?|categor(?:y|ies)|classify|theme)s?/[^/?#]+"
