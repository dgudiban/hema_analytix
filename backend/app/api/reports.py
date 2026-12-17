"""Report endpoints: upload, analyze, list, fetch, and trends.

Every endpoint requires a logged-in patient and only ever touches that
patient's own reports — no cross-account data is reachable.
"""
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.api.family import _owned_member
from app.models.db import get_db
from app.models.entities import Report, Result, User
from app.schemas.dto import (
    AnalyzeResponse,
    CompareResponse,
    ExplainResponse,
    ReportDetail,
    ReportSummary,
    TrendResponse,
    UploadResponse,
)
from app.services import (
    ai_extract_service,
    ai_service,
    analysis_service,
    normalize_service,
    parse_service,
    pdf_service,
    trend_service,
)
from app.utils.dates import parse_report_date
from app.utils.spec import get_biomarkers
from app.utils.units import convert_value, normalize_unit

router = APIRouter()


def _owned_report(db: Session, report_id: int, user: User) -> Report:
    report = db.get(Report, report_id)
    if report is None or report.user_id != user.id:
        raise HTTPException(status_code=404, detail="Report not found.")
    return report


@router.post("/upload", response_model=UploadResponse)
async def upload_report(
    file: UploadFile = File(...),
    member_id: int | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in pdf_service.ALLOWED_SUFFIXES:
        raise HTTPException(
            status_code=400, detail="Only PDF and image files (JPG, PNG) are accepted."
        )
    # Validate the family profile scope before ingesting anything.
    if member_id is not None:
        _owned_member(db, member_id, user)
    try:
        saved_path = pdf_service.save_upload(file.filename, file.file)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    ingested = pdf_service.ingest(saved_path)
    text, pages, notes = ingested["text"], ingested["pages"], ingested["notes"]
    report_date = parse_report_date(text, fallback=date.today())

    report = Report(
        user_id=user.id,
        member_id=member_id,
        filename=saved_path.name,
        raw_text=text,
        report_date=report_date,
        source_type=ingested["source_type"],
    )
    db.add(report)
    db.commit()
    db.refresh(report)

    return {
        "report_id": report.id,
        "filename": report.filename,
        "report_date": report.report_date,
        "text_preview": text[:300],
        "pages": pages,
        "note": "; ".join(notes) if notes else None,
        "source_type": ingested["source_type"],
    }


@router.post("/{report_id}/analyze", response_model=AnalyzeResponse)
def analyze_report(
    report_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    report = _owned_report(db, report_id, user)

    # AI transcription first (transcribes printed facts only — status stays
    # deterministic); rule-based parser is the automatic fallback.
    parsed, extraction_source = ai_extract_service.extract(
        report.raw_text or "", get_biomarkers()
    )
    report.extraction_source = extraction_source
    normalized = normalize_service.normalize(parsed)
    with_calculated = normalize_service.add_calculated(normalized)
    analyzed = analysis_service.analyze(with_calculated)
    # Rows the report printed but gave no range/flag for (status "unknown")
    # are kept: shown without judgement and counted in trends, instead of
    # silently vanishing. Calculated rows without a range stay dropped — a
    # derived number with nothing to judge it against adds noise.
    analyzed = [
        a
        for a in analyzed
        if a.get("status") != "unknown" or a.get("source") == "reported"
    ]

    # Re-analysis replaces previous results (idempotent).
    db.query(Result).filter(Result.report_id == report.id).delete()
    for item in analyzed:
        db.add(
            Result(
                report_id=report.id,
                biomarker_id=item["biomarker_id"],
                standard_name=item["standard_name"],
                original_name=item["original_name"],
                value=item["value"],
                unit=item["unit"],
                status=item["status"],
                ref_low=item.get("ref_low"),
                ref_high=item.get("ref_high"),
                flag=item.get("flag"),
                source=item["source"],
                method=item.get("method"),
            )
        )
    db.commit()

    summary = analysis_service.summarize(
        analyzed, interpretation=parse_service.extract_interpretation(report.raw_text or "")
    )
    explanation, _reason = ai_service.explain_report(analyzed, summary)
    ai_explanation = ai_service.ensure_closing_line(explanation)
    # Persist with the results it describes (None clears any stale text
    # from a previous analysis of different results).
    report.ai_explanation = ai_explanation
    db.commit()

    return {
        "report_id": report.id,
        "results": analyzed,
        "summary": summary,
        "ai_explanation": ai_explanation,
        "extraction_source": extraction_source,
        "extraction_detail": ai_extract_service.last_run,
    }


# Registered BEFORE /{report_id} so the literal "trends" segment can never
# collide with a report id (report_id is int-typed anyway).
@router.get("/trends/{biomarker_id}", response_model=TrendResponse)
def get_trend(
    biomarker_id: str,
    member_id: int | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if member_id is not None:
        _owned_member(db, member_id, user)
    trend = trend_service.get_trend(
        db, biomarker_id, user_id=user.id, member_id=member_id
    )
    if trend is None:
        raise HTTPException(
            status_code=404, detail=f"No results found for {biomarker_id}."
        )
    return trend


@router.get("", response_model=list[ReportSummary])
def list_reports(
    member_id: int | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if member_id is not None:
        _owned_member(db, member_id, user)
    q = db.query(Report).filter(Report.user_id == user.id)
    if member_id is None:
        q = q.filter(Report.member_id.is_(None))
    else:
        q = q.filter(Report.member_id == member_id)
    reports = q.order_by(Report.id.desc()).all()
    return [
        {
            "id": r.id,
            "filename": r.filename,
            "report_date": r.report_date,
            "uploaded_at": r.uploaded_at,
            "result_count": len(r.results),
            "member_id": r.member_id,
        }
        for r in reports
    ]


def _result_out(r: Result) -> dict:
    return {
        "biomarker_id": r.biomarker_id,
        "standard_name": r.standard_name,
        "original_name": r.original_name,
        "value": r.value,
        "unit": r.unit,
        "status": r.status,
        "ref_low": r.ref_low,
        "ref_high": r.ref_high,
        "flag": r.flag,
        "source": r.source,
        "method": r.method,
    }


@router.get("/compare", response_model=CompareResponse)
def compare_reports(
    a: int,
    b: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Side-by-side comparison of two of the patient's reports.

    Rows carry ``change`` markers: up / down / same / new / missing.
    Direction is never labeled as better or worse.
    """
    ra = _owned_report(db, a, user)
    rb = _owned_report(db, b, user)
    if ra.member_id != rb.member_id:
        raise HTTPException(
            status_code=400,
            detail="Both reports must belong to the same profile to compare.",
        )

    def side(r: Report) -> dict:
        return {"id": r.id, "filename": r.filename, "report_date": r.report_date}

    am = {r.biomarker_id: r for r in ra.results}
    bm = {r.biomarker_id: r for r in rb.results}
    rows = []
    for bid in sorted(
        set(am) | set(bm), key=lambda x: (am.get(x) or bm.get(x)).standard_name
    ):
        ra_r, rb_r = am.get(bid), bm.get(bid)
        std = (ra_r or rb_r).standard_name
        unit = (rb_r or ra_r).unit
        # Labs report cell counts in different units (lakhs/cumm vs K/uL,
        # raw cumm vs K/uL). Convert the first report's value and range
        # into the second report's unit so deltas are real, not unit noise.
        a_value = ra_r.value if ra_r else None
        a_ref_low = ra_r.ref_low if ra_r else None
        a_ref_high = ra_r.ref_high if ra_r else None
        if (
            ra_r is not None
            and rb_r is not None
            and normalize_unit(ra_r.unit) != normalize_unit(rb_r.unit)
        ):
            converted = convert_value(a_value, ra_r.unit, rb_r.unit)
            if converted is not None:
                a_value = converted
                a_ref_low = convert_value(a_ref_low, ra_r.unit, rb_r.unit)
                a_ref_high = convert_value(a_ref_high, ra_r.unit, rb_r.unit)
        b_value = rb_r.value if rb_r else None
        if a_value is not None and b_value is not None:
            if b_value > a_value:
                change = "up"
            elif b_value < a_value:
                change = "down"
            else:
                change = "same"
        elif rb_r is not None:
            change = "new"
        else:
            change = "missing"
        rows.append(
            {
                "biomarker_id": bid,
                "standard_name": std,
                "unit": unit,
                "a_value": a_value,
                "b_value": b_value,
                "a_status": ra_r.status if ra_r else None,
                "b_status": rb_r.status if rb_r else None,
                # Per-side printed ranges, for the timeline's healthy band
                # (second report's range wins, first's is the fallback).
                "a_ref_low": a_ref_low,
                "a_ref_high": a_ref_high,
                "b_ref_low": rb_r.ref_low if rb_r else None,
                "b_ref_high": rb_r.ref_high if rb_r else None,
                "change": change,
            }
        )
    return {"a": side(ra), "b": side(rb), "rows": rows}


@router.get("/{report_id}", response_model=ReportDetail)
def get_report(
    report_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    report = _owned_report(db, report_id, user)
    results_out = [_result_out(r) for r in report.results]
    return {
        "id": report.id,
        "filename": report.filename,
        "report_date": report.report_date,
        "uploaded_at": report.uploaded_at,
        "results": results_out,
        "summary": analysis_service.summarize(results_out),
        "extraction_source": report.extraction_source or "rules",
        "member_id": report.member_id,
        "ai_explanation": report.ai_explanation,
    }


@router.post("/{report_id}/explain", response_model=ExplainResponse)
def explain_saved_report(
    report_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Generate (or return the stored) AI explanation for a saved report.

    The analyze-time attempt runs right after extraction has spent the
    free-tier quota and often fails rate-limited; this on-demand path
    retries with backoff and persists the result, so a saved report's
    explanation is generated once and kept.
    """
    report = _owned_report(db, report_id, user)
    if report.ai_explanation:
        return {"ai_explanation": report.ai_explanation, "reason": None}
    results_out = [_result_out(r) for r in report.results]
    summary = analysis_service.summarize(results_out)
    explanation, reason = ai_service.explain_report(
        results_out, summary, retry=True
    )
    ai_explanation = ai_service.ensure_closing_line(explanation)
    if ai_explanation:
        report.ai_explanation = ai_explanation
        db.commit()
    return {"ai_explanation": ai_explanation, "reason": reason}
