#!/usr/bin/env python3
"""
Feishu Image Renderer — 飞书图片排版引擎
用法: python feishu_render.py [text_content or stdin]
输出: D:/agent/data/feishu_output.png
"""
import sys, os, json, io, subprocess
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
import textwrap

OUTPUT_PATH = Path("D:/agent/data/feishu_output.png")
FONT_PATH = "C:/Windows/Fonts/msyh.ttc"
FONT_SIZE_TITLE = 22
FONT_SIZE_BODY = 16
FONT_SIZE_SMALL = 13

# 格式化配置（原Kimi已移除，直接渲染原文本）
# DeepSeek formatting moved to cron-level prompt

def call_format(raw_text: str) -> str:
    """直接渲染原文本（格式化由cron的LLM在prompt层面完成）"""
    return raw_text

def render_text_to_image(text: str, output_path: Path) -> Path:
    """将文本渲染为飞书适配的PNG图片"""
    width = 600
    padding = 30
    line_spacing = 6
    section_spacing = 16

    # 加载字体
    try:
        font_title = ImageFont.truetype(FONT_PATH, FONT_SIZE_TITLE)
        font_body = ImageFont.truetype(FONT_PATH, FONT_SIZE_BODY)
        font_small = ImageFont.truetype(FONT_PATH, FONT_SIZE_SMALL)
    except Exception:
        font_title = ImageFont.load_default()
        font_body = font_title
        font_small = font_title

    # 计算行
    lines = []
    for raw_line in text.split('\n'):
        line = raw_line.strip()
        if not line:
            lines.append(('empty', ''))
            continue

        # 判断行类型
        is_title = line.startswith('━━━') or line.startswith('===')
        is_section = line.startswith('##') or line.startswith('【')

        if is_title:
            lines.append(('title', line.strip('━= ')))
        elif is_section:
            lines.append(('section', line.replace('#', '').replace('【', '').replace('】', '')))
        else:
            # 自动换行
            wrapped = textwrap.fill(line, width=22)
            for w in wrapped.split('\n'):
                lines.append(('body', w))

    # 计算图片高度
    total_height = padding * 2
    for ltype, ltext in lines:
        if ltype == 'empty':
            total_height += section_spacing
        elif ltype == 'title':
            total_height += FONT_SIZE_TITLE + line_spacing * 2 + section_spacing
        elif ltype == 'section':
            total_height += FONT_SIZE_BODY + section_spacing
        else:
            total_height += FONT_SIZE_BODY + line_spacing

    # 创建图片
    img = Image.new('RGB', (width, total_height), color=(28, 28, 32))
    draw = ImageDraw.Draw(img)

    y = padding
    for ltype, ltext in lines:
        if ltype == 'empty':
            y += section_spacing
            continue

        if ltype == 'title':
            font = font_title
            color = (255, 200, 60)  # 金色标题
            # 居中
            bbox = draw.textbbox((0, 0), ltext, font=font)
            tw = bbox[2] - bbox[0]
            x = (width - tw) // 2
        elif ltype == 'section':
            font = font_body
            color = (100, 200, 255)  # 蓝色板块
            x = padding
        else:
            font = font_body
            color = (220, 220, 230)  # 浅灰正文
            x = padding

        draw.text((x, y), ltext, font=font, fill=color)
        bbox = draw.textbbox((0, 0), ltext, font=font)
        y += (bbox[3] - bbox[1]) + line_spacing

        if ltype == 'title':
            y += section_spacing

    img.save(str(output_path), 'PNG')
    return output_path

def main():
    # 读取输入
    if len(sys.argv) > 1:
        text = ' '.join(sys.argv[1:])
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        print("Usage: python feishu_render.py <text> or pipe text via stdin", file=sys.stderr)
        sys.exit(1)

    if not text.strip():
        print("Empty input", file=sys.stderr)
        sys.exit(1)

    print(f"[Rendering {len(text)} chars...]", file=sys.stderr)

    # Step 1: 格式化
    formatted = call_format(text)

    # Step 2: 渲染图片
    render_text_to_image(formatted, OUTPUT_PATH)

    print(str(OUTPUT_PATH))

if __name__ == "__main__":
    main()
