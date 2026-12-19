#!/usr/bin/env python3
"""把整段 TTS 音频的句级时间对齐回显示字幕(faster-whisper + 归一化字符游标)。
输入 batch JSON: [{"id","wav","chunks":["显示句",...]}, ...]
输出 JSON: {id: [{"start","end","text"}...]}
TTS 音频是照稿念的,ASR 转写与稿面几乎零错(QC 实证 0.13%),
双指针顺序匹配足够稳;锚找不到时该句时长均分兜底。"""
import argparse, json, re, sys

def norm(s):
    s = s.lower().replace("索尔", "sol").replace("阿斯特拉", "astra").replace("露娜", "luna")
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", s)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", required=True)
    ap.add_argument("--whisper-model", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    from faster_whisper import WhisperModel
    batch = json.load(open(a.batch, encoding="utf-8"))
    model = WhisperModel(a.whisper_model, device="cpu", compute_type="int8")
    result = {}
    for item in batch:
        segsx, _ = model.transcribe(item["wav"], language="zh", beam_size=2, vad_filter=True, word_timestamps=True)
        segs_list = list(segsx)
        # 基于词级时间戳构建字符→(start, end) 映射，避免整段线性插值导致的语速漂移
        char_t = []
        wn_parts = []
        total = 0.0
        for s in segs_list:
            words = list(getattr(s, "words", None) or [])
            if words:
                for w in words:
                    wt = norm(w.word)
                    if not wt:
                        continue
                    ws = float(w.start)
                    we = max(ws + 0.02, float(w.end))
                    total = max(total, we)
                    wn_parts.append(wt)
                    n = len(wt)
                    for i, ch in enumerate(wt):
                        cs = ws + (we - ws) * i / n
                        ce = ws + (we - ws) * (i + 1) / n
                        char_t.append((cs, ce, ch))
            else:
                tx = norm(s.text)
                if not tx:
                    continue
                st, en = float(s.start), max(float(s.start) + 0.02, float(s.end))
                total = max(total, en)
                wn_parts.append(tx)
                n = len(tx)
                for i, ch in enumerate(tx):
                    cs = st + (en - st) * i / n
                    ce = st + (en - st) * (i + 1) / n
                    char_t.append((cs, ce, ch))
        wn = "".join(wn_parts)
        chunks = item["chunks"]
        pos = 0
        caps = []
        for k, cn in enumerate(chunks):
            cn_n = norm(cn)
            start_t = None
            if cn_n:
                probe = cn_n[: min(6, len(cn_n))]
                idx = wn.find(probe, pos)
                if idx < 0 and len(probe) > 3:
                    idx = wn.find(cn_n[:3], pos)
                if idx >= 0:
                    start_t = char_t[idx][0] if idx < len(char_t) else total
                    end_idx = min(idx + len(cn_n), len(char_t)) - 1
                    end_t = char_t[end_idx][1] if end_idx < len(char_t) else total
                    # 推进游标到本句主体之后，防止下一句误命中上一句末尾的同名实体词
                    pos = max(pos + len(probe), min(len(char_t), idx + max(len(probe), int(len(cn_n) * 0.65))))
            if start_t is None:
                # 兜底:从上一句结束位置均分剩余时长
                prev_end = caps[-1]["end"] if caps else 0.0
                remain = max(1, len(chunks) - k)
                step = max(0.3, (total - prev_end) / remain)
                start_t = prev_end
                end_t = min(total, prev_end + step)
            caps.append({"start": round(max(0.0, start_t), 3),
                         "end": round(min(total, max(start_t + 0.35, end_t)), 3),
                         "text": cn})
        # 严格单调防倒挂重叠，收尾句延到段末
        for k in range(1, len(caps)):
            if caps[k]["start"] < caps[k - 1]["start"] + 0.25:
                caps[k]["start"] = round(min(total, caps[k - 1]["end"]), 3)
            if caps[k - 1]["end"] > caps[k]["start"]:
                caps[k - 1]["end"] = caps[k]["start"]
            if caps[k]["end"] < caps[k]["start"] + 0.25:
                caps[k]["end"] = round(min(total, caps[k]["start"] + 0.35), 3)
        if caps:
            caps[-1]["end"] = round(total, 3)
        result[item["id"]] = caps
        print(f"[align] {item['id']}: {len(caps)} 句, 段长 {total:.2f}s", flush=True)
    json.dump(result, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

if __name__ == "__main__":
    main()
