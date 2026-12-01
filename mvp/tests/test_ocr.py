from pathlib import Path
import sys
import shutil
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr import parse_receipt, extract_document


def test_receipt_only_labeled_values():
    assert parse_receipt('Лицевой счёт 123456\nРасход: 125,5\nТариф: 7,2\nК оплате: 903,6\n2026-01-01') == {'consumption':125.5,'tariff':7.2,'amount':903.6}
    assert 'consumption' not in parse_receipt('Счёт 123\nИтого 999')
    assert 'consumption' not in parse_receipt('Расход 10\nРасход 20')


def test_real_local_ocr_on_synthetic_image(tmp_path):
    pytest.importorskip('pytesseract')
    if not shutil.which('tesseract'):
        pytest.skip('Tesseract not installed')
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.truetype('DejaVuSans.ttf', 64)
    except OSError:
        pytest.skip('Test font not installed')
    image = Image.new('RGB',(800,360),'white')
    draw = ImageDraw.Draw(image)
    for i, line in enumerate(('Consumption: 125.5','Tariff: 7.2','Total: 903.6')):
        draw.text((30,20+i*100),line,fill='black',font=font)
    path = tmp_path / 'receipt.png'
    image.save(path)
    result = extract_document(path,'receipt')
    assert result['value'] == pytest.approx(125.5), result
    assert result['fields']['amount'] == pytest.approx(903.6), result
