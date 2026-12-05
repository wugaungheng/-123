# -*- coding: utf-8 -*-
"""蒸馏数据采集：用思考型教师模型（gemma4:31b）生成「思考链+回答」SFT 数据。

产物：backend/training/data/distill_data.jsonl
格式：[{"messages": [{"role": "system", ...}, {"role": "user", ...}, {"role": "assistant", "content": "<thinking>\n...\n</thinking>\n<answer>\n...\n</answer>"}]}]
"""
import json
import os

import time
import urllib.request
__all__ = ["call_teacher", "main"]

OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
TEACHER_MODEL = "gemma4:26b"
OUT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "distill_data.jsonl")

SYSTEM_PROMPT = "你是一个强大的人工智能助手，名叫 IRE-AGI。回答前请先在脑中仔细思考推理过程，然后给出准确、简洁、可执行的回答。对计算、代码、文件、网络等任务给出可落地的具体方案。"

TASKS = [
    # 数学计算
    "计算 12345 * 6789 等于多少，并说明计算过程",
    "一个水池进水管 6 小时注满，出水管 8 小时排空，两个同时开多久注满？",
    "1+2+3+...+100 等于多少？给出推导过程",
    "某商品原价 500 元，先涨价 20%，再打八折，现价多少？",
    "求解方程 2x^2 - 5x + 2 = 0 的根",
    # 代码生成
    "写一个 Python 脚本，读取当前目录所有 txt 文件并统计总字数",
    "写一个 Python 函数，判断一个字符串是否为回文",
    "写 Python 代码用 matplotlib 画一个正弦曲线，保存为 png",
    "写一个 Python 脚本，递归列出指定目录下所有文件的大小",
    "用 Python 写一个简单的 HTTP 服务器，端口 8080",
    # 逻辑推理
    "有三个盒子，一个装苹果、一个装香蕉、一个装苹果和香蕉，标签全部贴错。从哪个盒子拿一个水果就能判断所有盒子的内容？",
    "甲乙丙三人中只有一人说真话：甲说'乙是凶手'，乙说'丙是凶手'，丙说'我不是凶手'。谁是凶手？",
    "一根绳子对折 3 次后从中间剪断，一共变成几段？",
    "5 个海盗分 100 枚金币，按规则提案，第一个海盗最多能拿多少？",
    "小明比小红大 3 岁，3 年后两人年龄之和是 27 岁，现在各多少岁？",
    # 文件与系统操作规划
    "我想把桌面上的所有图片按拍摄年份整理到子文件夹，给出完整操作方案",
    "C 盘空间不足，如何安全清理出 10GB 空间？列出检查项和操作步骤",
    "如何批量把 100 个 PDF 文件重命名为'文档_序号.pdf'格式？给出方案",
    "我下载了一个 zip 压缩包，想解压后把里面的图片按尺寸分类，怎么操作？",
    "如何查找电脑上所有超过 1GB 的大文件？给出 Windows 下的操作方法",
    # 工具调用规划（V8 场景）
    "用户说'帮我打开记事本并输入一句话'，你应该调用什么工具、按什么顺序执行？",
    "用户说'搜索今天的天气'，规划完整的执行步骤，包括工具选择",
    "用户要求'生成一张星空背景图并保存'，给出工具调用方案",
    "用户说'帮我算一下这个 Excel 里所有数字的总和'，规划执行流程",
    "用户问'我的显卡是什么型号'，如何获取并回答？",
    # 中文常识问答
    "解释什么是机器学习，并举两个生活中的例子",
    "为什么夏天比冬天热？用科学原理解释",
    "中国的四大发明是什么？各自有什么意义？",
    "什么是区块链？它和比特币什么关系？",
    "解释 TCP 三次握手的过程",
    # 综合任务
    "用户想把一段文字翻译成英文并保存到文件，给出完整操作方案",
    "用户要求'每天下午 3 点提醒我喝水'，怎么实现？",
    "用户说'帮我查一下电脑 CPU 占用率为什么高'，规划排查步骤",
    "如何把 Markdown 文档转换成 PDF？给出 Windows 上的方法",
    "用户想用 Python 抓取一个网页的标题，给出代码和步骤",
]

def call_teacher(prompt: str) -> dict:
    payload = {
        "model": TEACHER_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "options": {"num_predict": 2048, "temperature": 0.6},
    }
    req = urllib.request.Request(
        OLLAMA_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    data["_dt"] = time.time() - t0
    return data

def main():
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    existing = set()
    if os.path.exists(OUT_PATH):
        with open(OUT_PATH, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    existing.add(json.loads(line)["messages"][1]["content"])
                except Exception:
                    pass
    print(f"已有数据 {len(existing)} 条，待生成 {len(TASKS)} 条", flush=True)
    n_ok = 0
    with open(OUT_PATH, "a", encoding="utf-8") as f:
        for i, task in enumerate(TASKS, 1):
            if task in existing:
                print(f"[{i}/{len(TASKS)}] 跳过已有: {task[:30]}", flush=True)
                continue
            for attempt in range(3):
                try:
                    data = call_teacher(task)
                    thinking = (data.get("message") or {}).get("thinking", "") or ""
                    content = (data.get("message") or {}).get("content", "") or ""
                    if not content:
                        content = thinking or "(无输出)"
                    combined = f"<thinking>\n{thinking.strip()}\n</thinking>\n<answer>\n{content.strip()}\n</answer>"
                    record = {
                        "messages": [
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": task},
                            {"role": "assistant", "content": combined},
                        ]
                    }
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
                    f.flush()
                    n_ok += 1
                    print(f"[{i}/{len(TASKS)}] OK ({len(combined)} chars) {data.get('_dt', 0):.0f}s: {task[:30]}", flush=True)
                    break
                except Exception as exc:
                    print(f"[{i}/{len(TASKS)}] attempt {attempt+1} fail: {exc}", flush=True)
                    time.sleep(10)
            time.sleep(1)
    print(f"完成，本次新增 {n_ok} 条，总计 {len(existing) + n_ok} 条", flush=True)

if __name__ == "__main__":
    main()
