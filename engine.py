"""Conservative, evidence-backed checks. Never execute document instructions."""
import re

VALUE = re.compile(r"(设计压力|设计温度|工作压力|管径)\s*(?:不得低于|不应低于|至少|为|是|[:：=])\s*(\d+(?:\.\d+)?)\s*(MPa|kPa|℃|°C|mm)", re.I)
MINIMUM = re.compile(r"(设计压力|设计温度|工作压力|管径)\s*(?:不得低于|不应低于|至少)\s*(\d+(?:\.\d+)?)\s*(MPa|kPa|℃|°C|mm)", re.I)
AMBIGUOUS = ("适当", "尽快", "视情况")
REQUIRED_SECTION = re.compile(r"(?:必须|应当|应)包含[“\"]?([^”\"，。]{2,20})[”\"]?章节")

def compact(text):
    return re.sub(r"\s+", "", text or "")

def bbox_for(page, text):
    for line in page.get("lines", []):
        if compact(text) in compact(line["text"]):
            return line["bbox"]
    return None

def checks(pages, chunks):
    findings = []
    seen = set()
    if not chunks:
        findings.append({"type":"suspicious","severity":"medium","verification_state":"needs_review",
            "confidence":0.0,"title":"缺少可用参考资料",
            "description":"当前审核范围未匹配到可用参考资料，无法判断文档是否符合行业标准或项目要求。",
            "suggestion":"补充适用的标准、常识文档或项目案例后重新审核。",
            "source_page":1,"source_text":pages[0]["text"][:80] if pages else "", "source_bbox":None,"evidence":[]})
    source_values = {}
    for page in pages:
        for match in VALUE.finditer(compact(page["text"])):
            key, number, unit = match.groups()
            source_values.setdefault((key, unit.lower()), []).append((float(number), page, match.group(0)))
    requirements = {}
    for chunk in chunks:
        for req in MINIMUM.finditer(compact(chunk["text"])):
            key, minimum, unit = req.groups()
            requirements.setdefault((key,unit.lower()),[]).append((float(minimum),chunk,req.group(0)))
    priority = {"standard":0,"knowledge":1,"case":2}
    for (key,unit_key), candidates in requirements.items():
        best = min(priority.get(x[1].get("category"),2) for x in candidates)
        selected = [x for x in candidates if priority.get(x[1].get("category"),2)==best]
        threshold = max(x[0] for x in selected)
        relevant = [x for x in selected if x[0]==threshold]
        conflicting = len({x[0] for x in selected})>1
        unit_match = next((m.group(3) for m in MINIMUM.finditer(compact(relevant[0][1]["text"]))),unit_key)
        for number,page,source in source_values.get((key,unit_key),[]):
            if number >= threshold:
                continue
            signature=(key,unit_key,page["page_no"],number,threshold)
            if signature in seen:
                continue
            seen.add(signature)
            uncertain = conflicting or (page.get("confidence") is not None and page["confidence"] < 0.65) or any(x[1].get("ocr_confidence") is not None and x[1]["ocr_confidence"] < 0.65 for x in relevant)
            evidence = [{"reference_version_id":chunk["reference_version_id"],"chunk_id":chunk["id"],
                         "page_no":chunk["page_no"],"section":chunk["section"],"text":quote}
                        for _,chunk,quote in selected]
            findings.append({"type":"conflict","severity":"high","verification_state":"needs_review" if uncertain else "supported",
                "confidence":0.5 if uncertain else 1.0,"title":f"{key}低于参考要求",
                "description":f"待审文档的{key}为 {number:g} {unit_match}，参考资料要求至少 {threshold:g} {unit_match}。"+("同级参考资料要求不一致，请人工核对。" if conflicting else ""),
                "suggestion":"核对适用范围并修订该指标。","source_page":page["page_no"],"source_text":source,
                "source_bbox":bbox_for(page,source),"evidence":evidence})
    for (key, unit), occurrences in source_values.items():
        values = {x[0] for x in occurrences}
        if len(values) > 1:
            first = occurrences[0]
            findings.append({"type": "inconsistent", "severity": "medium", "verification_state": "supported",
                "confidence": 1.0, "title": f"{key}在文档内不一致", "description": f"同一文档出现多个{key}数值：{sorted(values)} {unit}。",
                "suggestion": "核对各处数值及适用对象。", "source_page": first[1]["page_no"],
                "source_text": first[2], "source_bbox": bbox_for(first[1],first[2]), "evidence": []})
    whole_document = compact("".join(p["text"] for p in pages))
    for chunk in chunks:
        for match in REQUIRED_SECTION.finditer(compact(chunk["text"])):
            section = match.group(1)
            if section not in whole_document:
                findings.append({"type":"missing","severity":"medium","verification_state":"needs_review",
                    "confidence":0.7,"title":f"可能缺少{section}章节",
                    "description":f"参考资料要求包含{section}章节，当前解析文本未检索到该章节；请核对扫描质量和实际内容。",
                    "suggestion":"核对全文后补充章节或确认该条款是否适用。",
                    "source_page":1,"source_text":pages[0]["text"][:80] if pages else "", "source_bbox":None,
                    "evidence":[{"reference_version_id":chunk["reference_version_id"],"chunk_id":chunk["id"],
                                 "page_no":chunk["page_no"],"section":chunk["section"],"text":match.group(0)}]})
    for page in pages:
        for term in AMBIGUOUS:
            if term in page["text"]:
                findings.append({"type": "ambiguous", "severity": "low", "verification_state": "needs_review",
                    "confidence": 0.5, "title": "表述需要明确", "description": f"文档使用了“{term}”，应确认具体标准或期限。",
                    "suggestion": "补充可执行的条件或时间要求。", "source_page": page["page_no"],
                    "source_text": term, "source_bbox": bbox_for(page,term), "evidence": []})
    if any(p.get("confidence") is not None and p["confidence"] < 0.65 for p in pages):
        low = next(p for p in pages if p.get("confidence") is not None and p["confidence"] < 0.65)
        findings.append({"type": "suspicious", "severity": "medium", "verification_state": "needs_review",
            "confidence": low["confidence"], "title": "OCR 结果需要人工核对",
            "description": "该页文字识别置信度较低或未识别到文字。", "suggestion": "对照原图核对该页。",
            "source_page": low["page_no"], "source_text": low["text"][:80], "source_bbox": low.get("bbox"), "evidence": []})
    return findings

