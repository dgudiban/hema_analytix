"""Pydantic request/response models (DTOs)."""
from datetime import date, datetime

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str


class BiomarkerSpec(BaseModel):
    biomarker_id: str
    standard_name: str
    category: str
    common_aliases: list[str]
    typical_units: str
    description: str
    supports_trend: bool
    calculation_type: str
    special_handling: str


class UploadResponse(BaseModel):
    report_id: int
    filename: str
    report_date: date | None = None
    text_preview: str
    pages: int
    note: str | None = None
    source_type: str = "pdf"  # "pdf" | "scanned_pdf" | "mixed_pdf" | "image"


class ResultOut(BaseModel):
    biomarker_id: str
    standard_name: str
    original_name: str
    value: float
    unit: str
    status: str  # "LOW" | "NORMAL" | "HIGH" | "unknown"
    ref_low: float | None = None
    ref_high: float | None = None
    flag: str | None = None  # lab's printed flag word, e.g. "Low"
    source: str  # "reported" | "calculated"
    method: str | None = None


class AnalyzeResponse(BaseModel):
    report_id: int
    results: list[ResultOut]
    summary: str
    ai_explanation: str | None = None
    extraction_source: str = "rules"  # "ai" when LLM transcription was used
    extraction_detail: dict = {}  # chunk outcome: chunks/ai_chunks/failed_chunks/fail_reasons


class ReportSummary(BaseModel):
    id: int
    filename: str
    report_date: date | None = None
    uploaded_at: datetime
    result_count: int
    member_id: int | None = None


class ReportDetail(BaseModel):
    id: int
    filename: str
    report_date: date | None = None
    uploaded_at: datetime
    results: list[ResultOut]
    summary: str = ""
    extraction_source: str = "rules"
    member_id: int | None = None
    ai_explanation: str | None = None


class ExplainResponse(BaseModel):
    ai_explanation: str | None = None
    # Why generation failed, when it did: "rate_limited" | "unavailable".
    reason: str | None = None


class FamilyMemberCreate(BaseModel):
    name: str
    relationship: str = "other"  # father|mother|spouse|son|daughter|other
    sex: str | None = None  # male|female|other
    date_of_birth: date | None = None


class FamilyMemberUpdate(BaseModel):
    name: str | None = None
    relationship: str | None = None
    sex: str | None = None
    date_of_birth: date | None = None


class FamilyMemberOut(BaseModel):
    id: int
    name: str
    relationship: str
    sex: str | None = None
    date_of_birth: date | None = None
    report_count: int = 0


class TrendPoint(BaseModel):
    report_date: str | None
    value: float
    unit: str
    ref_low: float | None = None
    ref_high: float | None = None
    status: str | None = None  # "LOW" | "NORMAL" | "HIGH" | "unknown"


class TrendExcludedPoint(TrendPoint):
    reason: str


class TrendResponse(BaseModel):
    biomarker_id: str
    standard_name: str
    unit: str
    points: list[TrendPoint]
    excluded: list[TrendExcludedPoint] = []
    direction: str  # "improving" | "declining" | "stable"


class CompareSide(BaseModel):
    id: int
    filename: str
    report_date: date | None = None


class CompareRow(BaseModel):
    biomarker_id: str
    standard_name: str
    unit: str | None = None
    a_value: float | None = None
    b_value: float | None = None
    a_status: str | None = None
    b_status: str | None = None
    # Per-side printed ranges, for the timeline's healthy band.
    a_ref_low: float | None = None
    a_ref_high: float | None = None
    b_ref_low: float | None = None
    b_ref_high: float | None = None
    # "up" | "down" | "same" | "new" | "missing" — direction only, never
    # presented as better/worse.
    change: str


class CompareResponse(BaseModel):
    a: CompareSide
    b: CompareSide
    rows: list[CompareRow]


class ChatMessage(BaseModel):
    role: str  # "user" | "assistant"
    content: str


class ChatRequest(BaseModel):
    message: str
    report_id: int | None = None
    history: list[ChatMessage] = []
    # Family profile scope; None = the account owner.
    member_id: int | None = None


class ChatSource(BaseModel):
    id: str
    title: str


class ChatResponse(BaseModel):
    answer: str
    model: str | None = None
    mode: str  # "hybrid" | "baseline"
    sources: list[ChatSource] = []
    used_biomarker_ids: list[str] = []
    numbers_grounded: bool = True
