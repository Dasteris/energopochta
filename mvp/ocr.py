"""Локальное OCR: только предварительные данные, без автоматического начисления."""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

NUMBER = r"\d+(?:[.,]\d+)?"


def parse_receipt(text: str) -> dict:
    """Распознаёт явно подписанные поля, а не произвольное последнее число."""
    patterns = {
        'consumption': r'(?:расход|потребление|consumption|volume)',
        'tariff': r'(?:тариф|tariff|rate)',
        'amount': r'(?:к\s*оплате|итого|amount\s*due|total)',
    }
    result = {}
    for key, label in patterns.items():
        matches = re.findall(r'(?im)^\s*' + label + r'\s*[:=]?\s*(' + NUMBER + r')(?=\s|$)', text)
        values = {float(x.replace(',', '.')) for x in matches}
        if len(values) == 1:
            result[key] = values.pop()
    return result


def extract_document(path: Path, document_type: str) -> dict:
    """OCR с оценкой уверенности Tesseract. Не выдаёт уверенность за вероятность точности."""
    import pytesseract
    from PIL import Image, ImageOps

    languages = set(pytesseract.get_languages(config=''))
    lang = '+'.join(x for x in ('rus', 'eng') if x in languages) or None
    with Image.open(path) as source:
        image = ImageOps.autocontrast(ImageOps.grayscale(ImageOps.exif_transpose(source)))
        image.thumbnail((2200, 2200))
        config = '--psm 6' if document_type == 'receipt' else '--psm 7 -c tessedit_char_whitelist=0123456789.,'
        data = pytesseract.image_to_data(image, lang=lang, config=config, output_type=pytesseract.Output.DICT, timeout=15)
    lines = defaultdict(list)
    confidences = []
    for i, word in enumerate(data['text']):
        word = word.strip()
        confidence = float(data['conf'][i])
        if not word or confidence < 0:
            continue
        key = tuple(data[k][i] for k in ('block_num', 'par_num', 'line_num'))
        lines[key].append(word)
        confidences.append(confidence)
    text = '\n'.join(' '.join(words) for words in lines.values())
    confidence = round(sum(confidences) / len(confidences), 1) if confidences else None
    fields = parse_receipt(text) if document_type == 'receipt' else {}
    if document_type != 'receipt':
        matches = re.findall(r'(?<![\d.,])' + NUMBER + r'(?![\d.,])', text)
        if len(matches) == 1:
            fields['consumption'] = float(matches[0].replace(',', '.'))
    return {'value': fields.get('consumption') if confidence is not None and confidence >= 60 else None,
            'confidence': confidence, 'fields': fields}
