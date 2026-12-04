from engine import checks
from io import BytesIO
from PIL import Image, ImageDraw
import pymupdf
from parser import extract

def page(text, confidence=None):
    return {"page_no":1,"text":text,"confidence":confidence,"bbox":None}

def chunk(text,category="standard",version="rv_1",confidence=None):
    return {"id":version,"reference_version_id":version,"page_no":1,"section":"1.1",
            "text":text,"category":category,"ocr_confidence":confidence}

def test_standard_overrides_case_and_duplicates_merge():
    result=checks([page("设计压力为 0.8 MPa")],[chunk("设计压力不得低于 1.0 MPa"),
        chunk("设计压力不得低于 2.0 MPa","case","rv_2"),chunk("设计压力不得低于 1.0 MPa")])
    conflicts=[f for f in result if f["type"]=="conflict"]
    assert len(conflicts)==1
    assert conflicts[0]["verification_state"]=="supported"
    assert "1 MPa" in conflicts[0]["description"]

def test_conflicting_standards_or_low_ocr_needs_review():
    result=checks([page("设计压力为 0.8 MPa")],[chunk("设计压力不得低于 1.0 MPa"),chunk("设计压力不得低于 1.2 MPa",version="rv_2")])
    assert result[0]["verification_state"]=="needs_review"
    result=checks([page("设计压力为 0.8 MPa",0.3)],[chunk("设计压力不得低于 1.0 MPa")])
    assert next(f for f in result if f["type"]=="conflict")["verification_state"]=="needs_review"

def test_missing_and_ambiguous_are_not_certified():
    result=checks([page("项目应尽快实施。")],[chunk("必须包含安全措施章节")])
    assert {f["type"] for f in result}=={"missing","ambiguous"}
    assert all(f["verification_state"]=="needs_review" for f in result)

def test_scanned_pdf_uses_real_ocr():
    image=Image.new("RGB",(600,150),"white")
    ImageDraw.Draw(image).text((30,50),"TEST 123456",fill="black")
    buffer=BytesIO(); image.save(buffer,"PNG")
    pdf=pymupdf.open(); page=pdf.new_page(width=600,height=150)
    page.insert_image(page.rect,stream=buffer.getvalue())
    parsed=extract(pdf.tobytes(),".pdf")
    assert parsed[0]["engine"]=="RapidOCR"
    assert "TEST" in parsed[0]["text"]
